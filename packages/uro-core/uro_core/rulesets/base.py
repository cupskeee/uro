"""Ruleset PORT — the interface + data contracts (docs/06).

Mechanics live behind this port; the core ring (pipeline) imports only these types and
the `Ruleset` Protocol, never a concrete ruleset (import-linter bans `rulesets.uro_basic`,
`rulesets.uro_pbta`). Everything here is deterministic value data — rolls come from the
injected `Rng`, so a beat replays identically.

GAME-AGNOSTIC BY CONSTRUCTION (OQ-13 → D-30). This port names NO game vocabulary: no
abilities, no hit points, no armour class, no DC, no attack/defend, no damage. A character
SHEET is an opaque `dict` whose shape each ruleset owns and validates internally (the same way
the store/projector already persist it, docs/07); a check yields a ruleset-declared graded
`outcome` string (d20 says {failure,success}; a PbtA 2d6 system says {miss,partial,full} — the
7-9 partial that a `bool` could not hold); encounter STATE is an opaque ruleset subclass the
runner never introspects. Two structurally-different built-ins prove it: `uro_basic` (d20:
ability scores, hp/ac, initiative attrition) and `uro_pbta` (PbtA: 4 stats, a harm clock,
move exchanges). Any d20 word appearing here again is a regression — it belongs in a ruleset.

A ruleset is constructed with its world's settings (`[ruleset.config]`, D-62) and validates them
itself; `config_schema()` publishes what it accepts. The port never reads them.
"""

from __future__ import annotations

import inspect
import json
import logging
from collections.abc import Sequence
from typing import Any, Protocol

from pydantic import BaseModel, ConfigDict, Field, ValidationError, field_validator

from uro_core.rulesets.rng import Rng

logger = logging.getLogger(__name__)

# The ruleset port's version (D-65). A ruleset declares the version it was written against as
# `api_version`; the registry refuses one that doesn't match, so a plugin built for an older or
# newer port fails loudly at load instead of breaking mid-beat. Bump it when the port changes.
# v1 = the D-63 port: settings (`config_schema`), `conclude_encounter`, `downtime`.
RULESET_API_VERSION = 1

# Every method a ruleset must provide (the Protocol below), checked by `ruleset_contract_problem`.
_PORT_METHODS = (
    "sheet_schema",
    "config_schema",
    "new_character",
    "progression",
    "affordances",
    "resolve_check",
    "start_encounter",
    "current_actor",
    "legal_actions",
    "npc_action",
    "resolve_action",
    "is_over",
    "sheets",
    "conclude_encounter",
    "downtime",
)


def ruleset_contract_problem(ruleset: Any, expected_id: str | None = None) -> str | None:
    """Why `ruleset` (an instance, or a ruleset class) can't serve on this port, or None: a str
    `id` (equal to `expected_id`, when given) and `version`, `api_version == RULESET_API_VERSION`,
    and every port method. Enforced by the registry on plugins and every built ruleset, and by the
    Engine on the ruleset it's given (D-65 review) — an incompatible one fails up front, never
    mid-beat."""
    rid = getattr(ruleset, "id", None)
    if not isinstance(rid, str) or not rid:
        return f"its id is {rid!r}, not a non-empty string"
    if expected_id is not None and rid != expected_id:
        return f"its id is {rid!r}, not its entry-point name {expected_id!r}"
    if not isinstance(getattr(ruleset, "version", None), str):
        return f"its version is {getattr(ruleset, 'version', None)!r}, not a string"
    declared = getattr(ruleset, "api_version", None)
    if declared != RULESET_API_VERSION:
        return f"built for ruleset port v{declared}; this engine implements v{RULESET_API_VERSION}"
    missing = [m for m in _PORT_METHODS if not callable(getattr(ruleset, m, None))]
    if missing:
        return f"missing port methods: {', '.join(missing)}"
    return None


# A character sheet is OPAQUE to the core: an arbitrary JSON object whose shape the bound
# ruleset defines and validates. The port neither reads nor writes its fields.
Sheet = dict[str, Any]


# --- character model ---


class ThreatScale(BaseModel):
    """The words a ruleset sizes a non-player character up by (D-116), lowest first, and how the
    extractor is told to pick one. The words and what they measure are the ruleset's: the engine
    carries one as an opaque string on the actor (a pack's `threat`, or the extractor's reading of
    the prose) and hands it back in `CharSpec.threat` the first time that actor needs a sheet.

    `measures` finishes the sentence "`threat` is …" in the extractor's prompt ("how dangerous
    they would be in a fight"); `examples` follows the list of words, in brackets.

    `kinds` (D-163) are what someone may BE, beside how much of a match they are: a game's own
    creatures or callings, in no order. The two are separate, so a threat is a word ("deadly"), a
    kind ("ogre"), or a word and then a kind ("deadly ogre"). What a deadly ogre is, and how it
    differs from any other, is the ruleset's or the world's to say. They come beside words, never
    alone: a scale with no words counts as none."""

    words: tuple[str, ...]
    measures: str
    examples: str = ""
    kinds: tuple[str, ...] = ()

    @field_validator("words", "kinds")
    @classmethod
    def _plain_words(cls, v: tuple[str, ...]) -> tuple[str, ...]:
        # the gauntlet compares a model's word lowercased and trimmed, so the scale's must be
        bad = [w for w in v if not w or w != w.strip().lower()]
        if bad or len(set(v)) != len(v):
            raise ValueError(f"threat words are distinct, lowercase and trimmed: {bad or v}")
        return v


def read_threat(text: str, words: Sequence[str], kinds: Sequence[str] = ()) -> str:
    """What a model wrote for a threat, as a scale's own `word`, `kind` or `word kind` (D-163), or
    "". A word beside a kind the scale doesn't have keeps the word."""
    said = " ".join(text.lower().split())
    plain = {k.replace("-", " ").replace("_", " "): k for k in kinds}  # an id, as a model says it
    plain |= {k: k for k in kinds}
    if said in words:
        return said
    if said in plain:
        return plain[said]
    for word in words:
        if said.startswith(f"{word} "):
            return f"{word} {plain.get(said[len(word) + 1 :], '')}".strip()
    return ""


def split_threat(scale: ThreatScale | None, threat: str) -> tuple[str, str]:
    """A threat as its (word, kind), either of them "" (D-163)."""
    if scale is None or not threat:
        return "", ""
    if threat in scale.words:
        return threat, ""
    if threat in scale.kinds:
        return "", threat
    for word in scale.words:
        if threat.startswith(f"{word} ") and threat[len(word) + 1 :] in scale.kinds:
            return word, threat[len(word) + 1 :]
    return "", ""


def join_threat(scale: ThreatScale, was: str, new: str) -> str:
    """What is noted of someone once `new` is shown of them (D-163): what was first noted stands,
    and a word or a kind it lacks is filled in beside it. Another game's word stands as it is."""
    (word, kind), (more_word, more_kind) = split_threat(scale, was), split_threat(scale, new)
    if was and not (word or kind):
        return was
    return f"{word or more_word} {kind or more_kind}".strip()


class Cue(BaseModel):
    """Something a ruleset asks to be told of when a beat's narration shows it happening to the
    acting character (D-122): a key of its own and a sentence saying what it means ("the
    character came to hold something they did not have before"). The engine understands neither:
    it hands them to the extractor, as it does the threat scale, and reports back which were seen.
    What, if anything, a cue changes is the game's to decide; the engine changes nothing."""

    key: str
    describes: str


def cues_of(ruleset: Any) -> list[Cue]:
    """The cues a ruleset declares, or none: an optional port hook (`cues()`). With none (or no
    ruleset bound) the extractor isn't asked for any and none is ever reported."""
    hook = getattr(ruleset, "cues", None)
    found = hook() if callable(hook) else None
    return [c if isinstance(c, Cue) else Cue.model_validate(c) for c in (found or [])]


def after_cues(ruleset: Any, sheet: Sheet | None, cues: list[Any]) -> Sheet | None:
    """The acting character's sheet after what the narration showed (D-156), through the ruleset's
    optional `on_cues(sheet, cues)`, or None when nothing changes: a game that keeps belongings or
    coin on the sheet moves them here. Called once for each told turn outside a fight, with no cues
    too. A ruleset that fails on a model's words changes nothing and never fails the turn."""
    hook = getattr(ruleset, "on_cues", None)
    if sheet is None or not callable(hook):
        return None
    try:
        new = hook(sheet, cues)
        if new is None or new == sheet:
            return None
        if not isinstance(new, dict):
            raise TypeError(f"on_cues returned {type(new).__name__}, not a sheet")
        json.dumps(new)  # what can't be stored would fail the turn after it was told
    except Exception as exc:
        logger.warning("ruleset on_cues failed; the sheet stays: %s", exc)
        return None
    return dict(new)


def award_for(ruleset: Any, plot: dict[str, Any]) -> Award | None:
    """What finishing a plot is worth to a character who was there (D-157), through the ruleset's
    optional `award_for(plot)` (`{thread_id, stakes}`), handed to its own `progression`. None for a
    ruleset without the hook, or one whose growth comes only from elsewhere."""
    fn = getattr(ruleset, "award_for", None)
    if not callable(fn):
        return None
    got = fn(plot)
    return None if got is None else Award.model_validate(got)


def catalogue(ruleset: Any, kind: str = "", entry: str = "") -> dict[str, Any] | None:
    """The rules' own words, to look up (D-158), through the ruleset's optional
    `catalogue(kind, entry)`: with neither, `{"kinds": [{"kind", "name", "secret"?}]}`; with a kind,
    `{"entries": [{"id", "name", ...}]}`; with both, the entry. A `secret` kind is an operator's.
    None for a ruleset without the hook, or for a kind or an entry it doesn't have."""
    fn = getattr(ruleset, "catalogue", None)
    got = fn(kind, entry) if callable(fn) else None
    return dict(got) if got is not None else None


def threat_scale(ruleset: Any) -> ThreatScale | None:
    """The ruleset's threat scale, or None: an optional port hook (`threat_scale()`). A ruleset
    without one (or with no ruleset bound) has no such word: the extractor isn't asked for one,
    a pack's `threat` is refused at validate, and one an actor already carries is not passed on."""
    hook = getattr(ruleset, "threat_scale", None)
    scale = hook() if hook is not None else None
    return scale if scale is not None and scale.words else None


def looks_of(ruleset: Any, sheet: Sheet) -> str:
    """How someone with this sheet looks out of the ordinary (D-163), through the ruleset's
    optional `looks(sheet)`: a few words for the narrator ("red-skinned and huge"), or "". A
    ruleset that fails at it says nothing, and never fails the turn."""
    fn = getattr(ruleset, "looks", None)
    if not callable(fn):
        return ""
    try:
        return " ".join(str(fn(sheet) or "").split())[:300]
    except Exception as exc:
        logger.warning("ruleset looks failed; nothing said of it: %s", exc)
        return ""


def threat_problem(ruleset: Any, word: str) -> str | None:
    """Why an authored threat word can't be used under this ruleset, or None."""
    if not word:
        return None
    scale = threat_scale(ruleset)
    if scale is None:
        return f"threat {word!r}: {getattr(ruleset, 'id', 'this ruleset')} reads no threat word"
    if split_threat(scale, word) == ("", ""):
        both = f", or with one of {', '.join(scale.kinds)}" if scale.kinds else ""
        return f"threat {word!r}: one of {', '.join(scale.words)}{both}"
    return None


class CharSpec(BaseModel):
    """Ruleset-opaque character-creation input. The ruleset interprets `data` (uro_basic reads
    `abilities`/`level`/`weapon_tier`; uro_pbta reads its stat spread + playbook). `threat` is one
    word of the ruleset's own `ThreatScale` (D-116), a kind of it, a word and a kind (D-163), or "";
    a value in `data` should win over what it implies. `player` is true when a player wrote the spec
    for their own character, and false for what a world's author or the engine makes (D-151), so a
    ruleset can hold players to limits an author is free of. `count` is how many alike this one
    sheet stands for (D-152): more
    than 1 only for a ruleset with `groups = True`, whose fights read such a sheet as a group.

    `facing` and `side` (D-163) are for a game that sizes people up against who they meet: the
    sheets of those on the other side of the fight this one is made for, and how many stand on
    its own side, itself included. Both are only told: a ruleset may make of them whatever its
    game does (a tougher creature, higher numbers, nothing). `facing` is empty when it isn't
    known, as for a sheet made by a world's author."""

    data: dict[str, Any] = Field(default_factory=dict)
    threat: str = ""
    player: bool = False
    count: int = Field(default=1, ge=1)
    facing: list[Sheet] = Field(default_factory=list)
    side: int = Field(default=1, ge=1)


class SpecProblem(BaseModel):
    """One reason a character spec can't be built (D-112), located like a rule-pack problem:
    `loc` is the path inside the spec's `data` (empty = the spec as a whole)."""

    loc: list[str | int] = Field(default_factory=list)
    message: str


class CharSpecError(ValueError):
    """`new_character` refuses a spec (D-112) with the ruleset's own problems. A ruleset may raise
    this, or a pydantic `ValidationError` from its own spec model; `build_character` turns either
    into problems. A ruleset that never raises accepts every spec, as before."""

    def __init__(self, problems: list[SpecProblem]) -> None:
        self.problems = problems
        super().__init__("; ".join(_problem_text(p) for p in problems) or "invalid spec")


def _problem_text(p: SpecProblem) -> str:
    return f"{'.'.join(str(x) for x in p.loc)}: {p.message}" if p.loc else p.message


def spec_problems(exc: Exception) -> list[SpecProblem]:
    """The located problems of a refused spec: a `CharSpecError`'s own, or a pydantic
    `ValidationError`'s (the ruleset validated `data` into its spec model)."""
    if isinstance(exc, CharSpecError):
        return exc.problems
    if isinstance(exc, ValidationError):
        return [
            SpecProblem(loc=[x for x in e["loc"] if isinstance(x, str | int)], message=e["msg"])
            for e in exc.errors(include_url=False)
        ]
    return [SpecProblem(message=str(exc) or type(exc).__name__)]


def build_character(ruleset: Any, spec: CharSpec, rng: Any) -> Sheet:
    """`ruleset.new_character`, with a refused spec as a `CharSpecError` whatever the ruleset
    raised (its own error, or a `ValidationError`/`ValueError`/`TypeError` from validating). A
    threat word outside the ruleset's own scale is not passed on (D-116): an actor keeps the word
    it was given under one game, and a campaign may play the same world by another (D-112), so at
    play time a foreign word means no hint. Authoring is where it is refused (`threat_problem`)."""
    if threat_problem(ruleset, spec.threat) is not None:
        spec = spec.model_copy(update={"threat": ""})
    try:
        sheet: Sheet = ruleset.new_character(spec, rng)
    except CharSpecError:
        raise
    except (ValidationError, ValueError, TypeError, KeyError) as exc:
        raise CharSpecError(spec_problems(exc)) from exc
    return sheet


def spec_schema_of(ruleset: Any) -> dict[str, Any]:
    """The JSON Schema of the `data` a ruleset's `new_character` takes (D-112), or `{}` (any object)
    for a ruleset that doesn't declare one. Optional on the port, so a v1 plugin still loads."""
    fn = getattr(ruleset, "spec_schema", None)
    return dict(fn()) if callable(fn) else {}


def check_holdings(ruleset: Any, holdings: list[Holding]) -> None:
    """A ruleset's say on the things a new character starts holding (D-113): its optional
    `check_holdings(holdings)` hook may raise `CharSpecError` (or a `ValidationError`/`ValueError`,
    turned into problems). A ruleset without the hook accepts any holdings."""
    fn = getattr(ruleset, "check_holdings", None)
    if not callable(fn):
        return
    try:
        fn(holdings)
    except CharSpecError:
        raise
    except (ValidationError, ValueError, TypeError, KeyError) as exc:
        raise CharSpecError(spec_problems(exc)) from exc


def join_encounter(
    ruleset: Any, state: EncounterState, combatant: Combatant, rng: Rng
) -> EncounterState | None:
    """The fight with `combatant` added to it (D-114), through the ruleset's optional
    `join_encounter(state, combatant, rng)`: where a latecomer falls in the turn order (and what
    it rolls for that) is the ruleset's. None for a ruleset without the hook: its fights take
    nobody after they start."""
    fn = getattr(ruleset, "join_encounter", None)
    if not callable(fn):
        return None
    joined: EncounterState = fn(state, combatant, rng)
    return joined


def leaving_sheet(ruleset: Any, state: EncounterState, actor_id: str) -> Sheet:
    """The sheet a combatant takes out of a fight that isn't decided for it (D-114: it left a
    fight that goes on, or the game closed the fight). The ruleset's optional
    `leave_encounter(state, actor_id)` tidies what only lasts a fight; without the hook, the sheet
    as the fight has it."""
    fn = getattr(ruleset, "leave_encounter", None)
    sheet: Sheet = fn(state, actor_id) if callable(fn) else ruleset.sheets(state)[actor_id]
    return sheet


def standing(ruleset: Any, state: EncounterState) -> frozenset[str] | None:
    """The combatants still in the fight (D-114): not beaten, not gone. The ruleset's optional
    `standing(state)`; None for a ruleset without the hook, which the engine reads as "everyone,
    until the fight ends"."""
    fn = getattr(ruleset, "standing", None)
    return frozenset(fn(state)) if callable(fn) else None


def creation_guidance(ruleset: Any, spec: CharSpec) -> dict[str, Any] | None:
    """What a spec still wants before it is a finished character (D-114): points to spend, picks
    to make, in the ruleset's own shape, through its optional `creation_guidance(spec)`. None for
    a ruleset without the hook (or a spec it can't read at all)."""
    fn = getattr(ruleset, "creation_guidance", None)
    if not callable(fn):
        return None
    try:
        guidance = fn(spec)
    except (CharSpecError, ValidationError, ValueError, TypeError, KeyError):
        return None
    return dict(guidance) if guidance is not None else None


def turn_acts(ruleset: Any, state: EncounterState, actor_id: str) -> dict[str, int] | None:
    """How many acts the fighter a fight waits on has in this turn (D-135), through the ruleset's
    optional `turn_acts(state, actor_id)`: `{"left": n, "of": m}`, so a client can say "2 moves
    this turn" without knowing what gives a turn its acts. None for a ruleset without the hook
    (a turn is then one action) or a state it can't read."""
    fn = getattr(ruleset, "turn_acts", None)
    if not callable(fn):
        return None
    try:
        acts = fn(state, actor_id)
    except (ValidationError, ValueError, TypeError, KeyError):
        return None
    if not isinstance(acts, dict):
        return None
    left, of = acts.get("left"), acts.get("of")
    if not isinstance(left, int) or not isinstance(of, int) or not 0 < left <= of:
        return None
    return {"left": left, "of": of}


# The most a ruleset's `fight_view` may weigh as JSON: it rides every turn's frame to every seat.
FIGHT_VIEW_MAX = 32_768


def fight_view(ruleset: Any, state: EncounterState) -> dict[str, Any] | None:
    """What a fight looks like now (D-136), through the ruleset's optional `fight_view(state)`:
    where everyone stands, the ground, a clock, whatever its game has. The engine reads none of
    it and hands it to every seat at the table, so it holds only what every player may see.
    None for a ruleset without the hook, or for a view that isn't a JSON object of at most
    `FIGHT_VIEW_MAX` bytes: a picture that can't be sent never stops the fight."""
    fn = getattr(ruleset, "fight_view", None)
    if not callable(fn):
        return None
    try:
        view = fn(state)
        if not isinstance(view, dict):
            return None
        raw = json.dumps(view, allow_nan=False)
    except Exception as exc:  # whatever a plugin's picture trips on, the fight goes on
        logger.warning("ruleset fight_view failed; sending none: %s", type(exc).__name__)
        return None
    if not view or len(raw.encode()) > FIGHT_VIEW_MAX:
        return None
    return dict(json.loads(raw))  # a copy, in the shapes a client will read


def sheet_reads(
    ruleset: Any, sheet: Sheet | None, holdings: list[Holding] | None = None
) -> dict[str, Any] | None:
    """How a character's sheet reads to its own player (D-119), through the ruleset's optional
    `sheet_reads(sheet[, holdings])`: for the values a ruleset keeps one way and says another (a
    rating kept as a step and read as "+3" or "3d6"), so no client works the reading out (given
    the holdings, it may also say a value as it stands with what is in use, D-132). The shape
    follows
    the sheet: `{<group>: {<member>: {"reads": str, ...}}}`. None for a ruleset without the hook,
    a character with no sheet, or a sheet it can't read."""
    fn = getattr(ruleset, "sheet_reads", None)
    if sheet is None or not callable(fn):
        return None
    try:
        # D-132: a ruleset that also reads what the character holds takes the holdings too
        takes = len(inspect.signature(fn).parameters) > 1
        reads = fn(sheet, holdings or []) if takes else fn(sheet)
    except (ValidationError, ValueError, TypeError, KeyError):
        return None
    return dict(reads) if reads else None


_SHEET_LINES = 12
_SHEET_LINE_CHARS = 300


def sheet_lines(ruleset: Any, sheet: Sheet | None) -> list[str]:
    """What a sheet says of its character in the game's own words, for the narrator (D-144),
    through the ruleset's optional `sheet_lines(sheet)`: how they stand, what they are good and
    bad at, what they have in use. A few short lines. [] for a ruleset without the hook, a
    character with no sheet, or one it can't read: the story is told without it."""
    fn = getattr(ruleset, "sheet_lines", None)
    if sheet is None or not callable(fn):
        return []
    try:
        lines = [" ".join(str(line).split())[:_SHEET_LINE_CHARS] for line in fn(sheet)]
    except Exception as exc:  # a plugin's description never fails a turn
        logger.warning("ruleset sheet_lines failed; told without it: %s", type(exc).__name__)
        return []
    return [line for line in lines if line][:_SHEET_LINES]


def best_and_worst(values: dict[str, int]) -> list[str]:
    """`Best at: …` and `Worst at: …` from a character's ratings by name; nothing when all are the
    same. Which way is up is the same in every game that has ratings to compare."""
    if len(set(values.values())) < 2:
        return []
    top, low = max(values.values()), min(values.values())
    return [
        "Best at: " + ", ".join(k for k, v in values.items() if v == top),
        "Worst at: " + ", ".join(k for k, v in values.items() if v == low),
    ]


def starting_holdings(ruleset: Any, spec: CharSpec) -> list[Holding]:
    """The things a spec gives its character to hold from the start (D-114: a kit the player
    picked), through the ruleset's optional `starting_holdings(spec)`. None for a ruleset without
    the hook. The engine makes them items; holding stays world state."""
    fn = getattr(ruleset, "starting_holdings", None)
    if not callable(fn):
        return []
    return [h if isinstance(h, Holding) else Holding.model_validate(h) for h in fn(spec)]


class Choice(BaseModel):
    """A choice a ruleset leaves for a player about their character (D-113): how it grows, what a
    setback costs. Ruleset-shaped and opaque to the engine: an id, the words to show, the options
    (each whatever the ruleset needs; it reads the answer). It lives in the SHEET, so it is
    event-sourced, forks with the character, and play never waits on it."""

    id: str
    prompt: str
    options: list[dict[str, Any]] = Field(default_factory=list)
    # A choice that is always there to be made, never something waiting to be settled (D-120):
    # what a character has in hand, say. A client lists it with the character rather than
    # announcing it, and answering it leaves it standing.
    standing: bool = False


def pending_choices(ruleset: Any, sheet: Sheet | None) -> list[Choice]:
    """The choices waiting on a character (D-113): the ruleset's optional `pending_choices(sheet)`,
    or none for a ruleset without the hook (or no sheet)."""
    fn = getattr(ruleset, "pending_choices", None)
    if sheet is None or not callable(fn):
        return []
    return [c if isinstance(c, Choice) else Choice.model_validate(c) for c in fn(sheet)]


class ChoiceAnswer(BaseModel):
    """What answering a choice did when it did more than change the chooser's sheet: the sheets of
    others it helped (D-154) and the in-fiction days it took (D-155)."""

    sheet: Sheet
    others: dict[str, Sheet] = Field(default_factory=dict)
    days: int = Field(default=0, ge=0, le=365)


def answer_choice(ruleset: Any, sheet: Sheet, choice_id: str, answer: dict[str, Any]) -> Sheet:
    """`answered`, for a caller who wants the chooser's sheet alone."""
    return answered(ruleset, sheet, choice_id, answer).sheet


def answered(
    ruleset: Any,
    sheet: Sheet,
    choice_id: str,
    answer: dict[str, Any],
    others: dict[str, Sheet] | None = None,
) -> ChoiceAnswer:
    """What follows when a player answers one of a sheet's pending choices (D-113), through the
    ruleset's optional `answer_choice(sheet, choice_id, answer) -> Sheet`, or `choose(sheet,
    choice_id, answer, others) -> ChoiceAnswer` for one whose answers reach others or take time
    (D-154, D-155). An answer it refuses raises `CharSpecError` (located under `answer`); a choice
    that isn't pending, too."""
    if choice_id not in {c.id for c in pending_choices(ruleset, sheet)}:
        raise CharSpecError([SpecProblem(loc=["choice_id"], message="no such pending choice")])
    full, fn = getattr(ruleset, "choose", None), getattr(ruleset, "answer_choice", None)
    if not callable(full) and not callable(
        fn
    ):  # a choice it raised but can't take: the ruleset's own fault
        raise CharSpecError([SpecProblem(message="this ruleset can't take an answer")])
    try:
        if callable(full):
            got = ChoiceAnswer.model_validate(full(sheet, choice_id, answer, others or {}))
            got.others = {a: s for a, s in got.others.items() if a in (others or {})}
        else:
            assert callable(fn)
            got = ChoiceAnswer(sheet=fn(sheet, choice_id, answer))
    except CharSpecError as exc:
        raise CharSpecError(
            [SpecProblem(loc=["answer", *p.loc], message=p.message) for p in exc.problems]
        ) from exc
    except (ValidationError, ValueError, TypeError, KeyError) as exc:
        raise CharSpecError(
            [SpecProblem(loc=["answer", *p.loc], message=p.message) for p in spec_problems(exc)]
        ) from exc
    return got


class Holding(BaseModel):
    """Something an actor holds (D-112), as checks and encounters see it: the item's id and name,
    and whatever opaque data a pack or a ruleset attached. Holding stays world state
    (`ItemCreated`/`ItemTransferred`); a ruleset may read this or ignore it."""

    item_id: str
    name: str
    data: dict[str, Any] = Field(default_factory=dict)


class Award(BaseModel):
    """Ruleset-opaque advancement input — the port fixes NO advancement vocabulary. d20 sends
    `{"levels": 1}` (advance by winning); PbtA sends `{"xp": 1}` (mark XP on a miss — advance by
    failing). Neither is privileged by the port."""

    data: dict[str, Any] = Field(default_factory=dict)


# --- free-roam checks ---


class Affordance(BaseModel):
    """A mechanically-backed verb the planner may invoke (docs/06, D-21). `stat` is a
    ruleset-defined key (NOT a fixed ability enum); `difficulty` is a ruleset-opaque hint the
    ruleset resolves however it likes (uro_basic: easy/medium/hard→DC; uro_pbta: ignored, 2d6 is
    self-scaling). `trigger_categories` are intent classes that MUST route through this affordance
    — plan validation enforces that deterministically given the planner's honest classification
    (docs/13); a misclassified intent can still slip through (consequence gating not built)."""

    id: str
    stat: str = ""  # ruleset stat key the check rolls against ("" → ruleset default)
    difficulty: str = ""  # ruleset-opaque difficulty hint
    trigger_categories: list[str] = Field(default_factory=list)
    starts_encounter: bool = False
    description: str = ""


class CheckRequest(BaseModel):
    """Input to `resolve_check`, ruleset-neutral: the opaque sheet, the stat key, the opaque
    difficulty hint, and a `modifiers` bag for ruleset-specific knobs (uro_basic reads
    `advantage`/`disadvantage`). The ruleset owns ALL resolution — there is no DC here."""

    sheet: Sheet
    stat: str = ""
    difficulty: str = ""
    modifiers: dict[str, Any] = Field(default_factory=dict)
    holdings: list[Holding] = Field(default_factory=list)  # what the actor holds (D-112)
    # D-153: what the plan says is being done, in its own words ("Detect Magic, as a ritual"), for
    # an affordance that stands for many things. Written by a model: read it as a hint.
    context: str = ""
    # D-154: who it is for, and the sheets of the others it may reach, by actor id. Given on the
    # acting player's own checks only. `target` is `actor` when it is for themself, and someone
    # with no sheet in `others` (or words that name nobody known) when they can't be reached now:
    # never do it to somebody else instead (D-160).
    actor: str = ""
    target: str = ""
    others: dict[str, Sheet] = Field(default_factory=dict)


class CheckResult(BaseModel):
    """A resolved check. `outcome` is a ruleset-declared graded band (the generalization that
    replaced d20's binary `success: bool` — so a 2d6 system's miss/partial/full survives). The
    pipeline reads `trace` (→ the narrator) and `sheet`; `detail` carries ruleset specifics (the
    roll, the DC, the 2d6 sum…) for debugging without shaping the contract.

    `sheet` is the actor's sheet AFTER the check when the check itself changed it — the ruleset
    applies its own rules (a pushed pool's strain, XP marked on a miss), exactly as an encounter's
    final sheets carry its harm. The engine commits it as `SheetUpdated`, opaque. None = the check
    left the sheet as it was."""

    outcome: str
    trace: str
    detail: dict[str, Any] = Field(default_factory=dict)
    sheet: Sheet | None = None
    # D-154: the sheets, among `CheckRequest.others`, this check changed: a friend healed or warded.
    # Committed with the turn like `sheet`. Only ever to help: what harms someone is a fight.
    others: dict[str, Sheet] = Field(default_factory=dict)
    # D-155: in-fiction days what was done takes (a night's rest is 1). The engine moves the clock
    # by them, or by what the player's own words pass when that is more.
    days: int = Field(default=0, ge=0, le=365)
    # The part of this check a PLAYER may see (D-112): the ruleset's choice, e.g. the acting
    # character's own dice, modifier and the band reached, never an opponent's hidden values.
    # None = nothing beyond `outcome` (the D-46 default). Sent on `beat_checks`/`beat_committed`.
    player_view: dict[str, Any] | None = None


# --- encounter mode ---


class Combatant(BaseModel):
    """A participant handed to `start_encounter` — actor id, team, and the opaque sheet. No
    initiative/hp here: how (or whether) turns are ordered is ruleset-internal state."""

    actor_id: str
    team: str  # e.g. "party" | "foes"; the ruleset's is_over decides what a decided fight means
    sheet: Sheet
    is_pc: bool = False  # a player character (engine-known): rulesets advance PCs, not every foe
    holdings: list[Holding] = Field(default_factory=list)  # what it holds (D-112)


class EncounterCtx(BaseModel):
    encounter_id: str
    combatants: list[Combatant]


class EncounterState(BaseModel):
    """OPAQUE, ruleset-owned turn/exchange state. The port carries only the id; each ruleset
    SUBCLASSES this with whatever it needs — uro_basic adds combatants/order/round/turn_index
    (initiative attrition); uro_pbta adds its move-exchange bookkeeping (no rounds). The runner
    (pipeline/encounter.py) NEVER introspects it: it advances the fight only through
    `current_actor`/`npc_action`/`resolve_action`/`is_over`/`sheets`. Was a d20-shaped struct
    (order/turn_index/round) before D-30."""

    model_config = ConfigDict(extra="allow")

    encounter_id: str


class ActionSpec(BaseModel):
    """A legal action offered on an actor's turn. `kind` is a ruleset-defined verb string (d20:
    attack/defend/flee; PbtA: a move name)."""

    kind: str
    targets: list[str] = Field(default_factory=list)


class Action(BaseModel):
    kind: str
    actor_id: str
    target_id: str | None = None
    data: dict[str, Any] = Field(default_factory=dict)  # ruleset extras


class ActionRefused(ValueError):
    """`resolve_action` can't play this action (D-149): a legal kind whose `data` asks for what the
    rules don't allow now (a square out of reach, a spell with no slot left). The words are for the
    player. The runner turns it into the same refusal an illegal kind gets, and commits nothing."""


class Effect(BaseModel):
    """A mechanical outcome of an action, ruleset-shaped. `kind` is ruleset-defined (uro_basic:
    damage/death; uro_pbta: condition/harm). The runner does NOT map effects to typed events —
    harm reaches the timeline through the ruleset-computed final SHEET (a `SheetUpdated`), so the
    port never assumes an hp scalar. Effects survive only as the human-readable `trace` and a
    coarse `result` label on `EncounterTurnTaken`."""

    kind: str
    actor_id: str
    payload: dict[str, Any] = Field(default_factory=dict)
    trace: str = ""
    # The part of this effect its ACTING character's player may see (D-118), like a check's
    # `player_view`: their own dice, modifier and the band reached. Set it only on the effect of
    # the action being resolved; None = nothing beyond the turn's result.
    player_view: dict[str, Any] | None = None
    # Whose roll `player_view` is, when it isn't the character whose action is being resolved
    # (D-119): a ruleset that resolves a whole round at once (uro_pool) names each striker here,
    # so a strike rolled on another fighter's turn still reaches its own player. "" = the actor.
    viewer: str = ""


class EncounterOutcome(BaseModel):
    """A decided encounter. `winner_team` (or None for a draw) + `out_of_fight` (actors removed
    — downed/dead/fled, the ruleset decides what that means) + `survivors`. No 'casualties' as a
    death claim: whether out-of-fight means dead is the ruleset's call and the caller's (a lost
    brawl → wounded, not a corpse)."""

    winner_team: str | None = None
    survivors: list[str] = Field(default_factory=list)
    out_of_fight: list[str] = Field(default_factory=list)
    # combatants who got away (D-114): neither standing nor beaten — a ruleset whose actions let
    # one leave lists them here, and the engine leaves them unwounded and unlooted
    fled: list[str] = Field(default_factory=list)
    detail: dict[str, Any] = Field(default_factory=dict)


class Ruleset(Protocol):
    """The mechanics plugin (docs/06). Deterministic: every random draw comes from `rng`. The
    core ring depends only on this Protocol; concrete rulesets are wired at the composition root
    and bound per world/campaign (docs/06, the registry — inc 6.2)."""

    id: str
    version: str
    api_version: int  # the port version it implements (RULESET_API_VERSION)

    def sheet_schema(self) -> dict[str, Any]: ...

    # Optional since D-112 (a ruleset without it still loads): `spec_schema()`, the JSON Schema of
    # the `CharSpec.data` its `new_character` takes; read through `spec_schema_of`.

    def config_schema(self) -> dict[str, Any]:
        """JSON schema of the settings a world may give this ruleset (`[ruleset.config]`, D-62).
        The ruleset is constructed with them and must refuse an unknown or invalid key."""
        ...

    def new_character(self, spec: CharSpec, rng: Rng) -> Sheet:
        """A sheet from a spec. May refuse one it can't build (D-112): raise `CharSpecError`, or
        let a `ValidationError` from its own spec model escape; an EMPTY spec must always build
        (it is what an unsheeted actor gets). Callers go through `build_character`."""
        ...

    def progression(self, sheet: Sheet, award: Award) -> Sheet: ...

    def affordances(self) -> list[Affordance]: ...

    def resolve_check(self, req: CheckRequest, rng: Rng) -> CheckResult: ...

    # --- encounter mode (the runner drives the loop through these; the state is opaque) ---

    def start_encounter(self, ctx: EncounterCtx, rng: Rng) -> EncounterState: ...

    def current_actor(self, state: EncounterState) -> str | None:
        """The actor to act next, or None when the encounter is decided — this is how the runner
        walks turns without knowing the ruleset's turn structure (initiative vs move-exchange)."""
        ...

    def legal_actions(self, state: EncounterState, actor_id: str) -> list[ActionSpec]: ...

    def npc_action(self, state: EncounterState, actor_id: str, rng: Rng) -> Action: ...

    def resolve_action(
        self, state: EncounterState, action: Action, rng: Rng
    ) -> tuple[EncounterState, list[Effect]]: ...

    def is_over(self, state: EncounterState) -> EncounterOutcome | None: ...

    # Optional since D-114 (a ruleset without them still loads; read through the module's
    # `join_encounter` / `standing`): `join_encounter(state, combatant, rng) -> EncounterState`
    # adds a combatant to a fight under way, and `standing(state)` lists who is still in it. Both
    # must be pure functions of their inputs and the Rng, like every encounter method: a fight
    # played turn by turn is rebuilt by replaying them. `leave_encounter(state, actor_id) -> Sheet`
    # is the sheet of one who leaves an undecided fight (read through `leaving_sheet`).

    def conclude_encounter(
        self, state: EncounterState, outcome: EncounterOutcome, pcs: frozenset[str]
    ) -> dict[str, Sheet]:
        """Every combatant's sheet once the fight is over — what gets committed (D-63). The
        ruleset's own aftermath goes here: advancement for the player characters in `pcs` (a d20
        level for winning, a milestone for surviving, XP for a missed move), as its settings say.
        Called once, after `is_over`. Returning `sheets(state)` unchanged is a valid answer."""
        ...

    def downtime(self, sheet: Sheet, days: int) -> Sheet | None:
        """This sheet after `days` of in-fiction downtime — rest, recovery (D-63) — or None when
        downtime changes nothing. Called for each of the ruleset's sheets on a branch whose time
        skips; the engine never decides what rest means."""
        ...

    def sheets(self, state: EncounterState) -> dict[str, Sheet]:
        """The current opaque sheet of every combatant, by actor_id — the runner persists these
        as `SheetUpdated` at encounter end, so ruleset-shaped harm (hp, a harm clock, conditions)
        reaches projections without the pipeline knowing the sheet's shape."""
        ...
