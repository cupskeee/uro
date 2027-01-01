"""The planner stage: schema, prompt, and deterministic plan validation (docs/05, 13, D-28).

The planner (an LLM role) classifies the player's intent and decides which ruleset
AFFORDANCES it invokes — without knowing the math (docs/06). Its output is a `BeatPlan`.
Between plan and mechanics sits deterministic **plan validation** (no LLM): affordances are
fenced to the ruleset's vocabulary, referenced actors must exist, and any trigger category
the planner recognizes MUST be invoked (D-21) — a check can't be dodged by phrasing. This is
the ONLY replanning point (nothing has streamed yet); a violation re-asks the planner.

Honest caveat (docs/13): validation sees only the planner's OWN structured paraphrase, so a
MISCLASSIFIED intent (planner omits the trigger) still slips through — consequence gating is
the intended backstop and is not built yet. So triggers are enforced *given honest
classification*, not by construction.
"""

from __future__ import annotations

import json
import re
from typing import Annotated, Any, Literal

from pydantic import AfterValidator, BaseModel, Field

from uro_core.pipeline.prompts import DEFAULT_ENV, PromptEnv
from uro_core.pipeline.recall import RecallBundle, scene_split
from uro_core.providers.base import Message
from uro_core.rulesets.base import Affordance

_SCENE_CHARS = 1500  # of the last narration the planner is shown (D-127)
_FOE_CHARS = 80  # of the words naming a foe the story showed

IntentClass = Literal["dialogue", "action", "movement", "examine", "meta"]
Mode = Literal["freeroam", "encounter", "downtime"]


MAX_FOES = 6  # named in one attack (D-152)
MAX_FOE_COUNT = 12  # of one kind


_BRACKETS = re.compile(r"\[([^\[\]]*)\]")


def read_ref(ref: str) -> str:
    """A person as a model writes them, read as one thing. The prompt lists them as
    "Brute [a:brute] (thug)", and that whole line, or a name in brackets, comes back as often as the
    id alone: the id when there is one, else the words."""
    m = _BRACKETS.search(ref)
    if m is None:
        return ref.strip()
    inside, before = m[1].strip(), ref[: m.start()].strip(" -")
    an_id = ":" in inside or re.fullmatch(r"[0-9A-Z]{26}", inside)
    return inside if an_id or not before else before


Ref = Annotated[str, AfterValidator(read_ref)]


_TOLD_APART = re.compile(r",|\s(?:of|with|in|on|at|by|near|who|whose|holding|wielding|carrying)\s")


def same_kind(one: str, other: str) -> bool:
    """Whether two canonical names are words for one kind of foe: the same once what they hold or
    where they stand is left off ("bruiser with a club"), or one with more said before it ("nearer
    bruiser"). "Guard captain" is not a guard."""
    a, b = (_TOLD_APART.split(n, maxsplit=1)[0].split() for n in (one, other))
    short, long = sorted((a, b), key=len)
    return bool(short) and long[-len(short) :] == short


class PlanFoe(BaseModel):
    """One of those an attack is on (D-152): someone ON STAGE by id, or a few words for someone the
    story shows, with how many of them there are and how dangerous each looks."""

    name: Ref
    count: int = 1
    threat: str = ""


class PlanMechanic(BaseModel):
    affordance: str
    actor: Ref = ""  # actor id performing the check; "" → the player character
    target: Ref = ""
    context: str = ""
    # D-127: who an attack is on when the story shows them and nobody ON STAGE is them (a guard
    # the narrator never named): a few words as the story has it, and how dangerous they look.
    # D-163: `foe_threat` may be said of a `target` too. It counts only until they have a sheet,
    # beside what was noted of them before.
    foe: Ref = ""
    foe_threat: str = ""
    # D-152: everyone the attack is on when they are several, and who ON STAGE fights beside the
    # one attacking. `foe` is a list of one.
    foes: list[PlanFoe] = Field(default_factory=list)
    allies: list[Ref] = Field(default_factory=list)


class ModeTransition(BaseModel):
    to: Mode
    cause: str = ""


class AskedPlan(BaseModel):
    """What the planner is asked for (D-147): what the rules need before anything is told, and no
    more. Every word it writes is a wait before the story starts."""

    intent_class: IntentClass = "action"
    targets: list[str] = Field(default_factory=list)
    triggers: list[str] = Field(default_factory=list)  # trigger categories the intent falls into
    mechanics: list[PlanMechanic] = Field(default_factory=list)


class BeatPlan(AskedPlan):
    """Planner output (docs/13 BeatPlan v0, + `triggers` for deterministic D-21 enforcement). The
    fields below are read from a plan a host supplies (B9); the model is no longer asked for them:
    what to do next is offered by the one who reads the narration (D-128)."""

    speakers: list[str] = Field(default_factory=list)
    # Advisory only — the pipeline decides the encounter transition from the invoked
    # `starts_encounter` affordance (mechanics-gated, D-21/D-26), NOT from this field.
    mode_transition: ModeTransition | None = None
    narration_directives: str = ""
    suggestions: list[str] = Field(default_factory=list)


# What a trigger category looks like in play, for the ones several games share. Shown only with an
# affordance THIS game has for it: naming `persuade` to a game without one got it invoked (D-147).
_LOOKS_LIKE = {
    "change_disposition": "talking a guard into standing down",
    "violence": "swinging a blade at someone",
    "danger": "climbing a sea wall, rowing through rising surf or forcing a lock",
}


def _examples(affordances: list[Affordance]) -> list[str]:
    """One sentence for each shared trigger this game answers, with its own affordance's name."""
    out = []
    for trigger, looks in _LOOKS_LIKE.items():
        first = next((a.id for a in affordances if trigger in a.trigger_categories), None)
        if first is not None:
            out.append(f"For example {looks} is `{trigger}`: invoke `{first}` or another with it.")
    return out


def build_planner_messages(
    affordances: list[Affordance],
    recall: RecallBundle,
    pc_actor_id: str,
    intent_text: str,
    *,
    env: PromptEnv | None = None,
    threat_words: tuple[str, ...] | list[str] | None = None,
    threat_kinds: tuple[str, ...] | list[str] | None = None,
) -> list[Message]:
    aff_lines = "\n".join(
        f"- {a.id} (stat {a.stat}, triggers {a.trigger_categories}"
        f"{', STARTS AN ENCOUNTER' if a.starts_encounter else ''}): {a.description}"
        for a in affordances
    )
    # D-145: who is there, as the last turn left it; without that, whoever was named lately
    away = {a.actor_id for a in scene_split(recall.scene, recall.actors)[1]} if recall.scene else {}
    present = (
        "\n".join(
            f"- {a.name} [{a.actor_id}] ({a.role})"
            + (
                " — NOT here, only spoken of"
                if a.actor_id in away and a.actor_id != pc_actor_id
                else ""
            )
            for a in recall.actors
        )
        or "(no named NPCs on stage)"
    )
    # D-127: what was last told, so the planner knows who is in the scene beyond the named: the
    # story's unnamed people (a watchman, a hooded figure) are there to be spoken to or struck.
    last = recall.recent_beats[-1].narration.strip() if recall.recent_beats else ""
    scene = f"THE STORY JUST NOW:\n{last[-_SCENE_CHARS:]}\n\n" if last else ""
    scale = ", ".join(threat_words or ())
    if scale and threat_kinds:  # D-163: what they are, beside how dangerous
        scale += (
            f"; or what they ARE, when it is one of: {', '.join(threat_kinds)}; or both, when the "
            f'story shows one out of the ordinary for its kind ("{threat_words[-1]} '  # type: ignore[index]
            f'{threat_kinds[0]}")'
        )
    user = (
        f"YOU (the player character) ARE actor {pc_actor_id or '(unknown)'}.\n\n"
        f"AFFORDANCES:\n{aff_lines}\n\nON STAGE:\n{present}\n\n"
        f"{scene}"
        f"PLAYER INTENT: {intent_text}\n\n"
        # Two rules the live run showed a small planner needs spelled out: pick the encounter
        # affordance when the intent is violent, and use the bracketed ids for actor/target.
        "RULES: If the intent attacks, fights, or takes something by force from someone ON STAGE, "
        "you MUST include a mechanic whose affordance is the one marked STARTS AN ENCOUNTER, with "
        "`target` set to that actor. For `actor`/`target`, use the exact bracketed id from "
        "ON STAGE (e.g. a:cass) — never a bare name. If the one attacked is in the story but is "
        "NOT listed ON STAGE (someone unnamed: a guard, a hooded figure), leave `target` empty and "
        'set `foe` to a few words naming them as the story does ("the hooded cultist")'
        + (f", and `foe_threat` to how dangerous they look, one of: {scale}" if scale else "")
        + (
            # D-163: live, "the one nobody has ever beaten" was said of someone by name, and lost
            ". Set `foe_threat` for a `target` ON STAGE too, but only when the story or the "
            "intent says how dangerous THEY are, or that they are out of the ordinary for their "
            "kind; else leave it out"
            if scale
            else ""
        )
        + ". Someone the story shows is there to be fought: never plan as if they were absent. "
        # D-152: live, two bruisers stood there and one of them fought
        "When MORE THAN ONE of them will fight, leave `foe` empty and list every one in `foes`, "
        "the one attacked first and counted once: "
        "`name` is the bracketed id of someone ON STAGE, else a few words in the singular "
        '("bruiser"), `count` how many of that kind'
        + (", `threat` as for `foe_threat`" if scale else "")
        + ". In `allies` put the ids of those ON STAGE and here who fight on the player's side "
        "(a companion, a hired guard); never someone who only watches. In any other mechanic, "
        "`target` is who it is done to or for (`allies` the others it is for), and `context` says "
        "what is done in a few words: the spell, thing or ability BY NAME when the player names "
        "one.\n\n"
        'Return JSON: {"intent_class": "dialogue|action|movement|examine|meta", '
        '"targets": [ids], "triggers": [categories], '
        '"mechanics": [{"affordance","actor","target","context","foe","foe_threat",'
        '"foes": [{"name","count","threat"}],"allies": [ids]}]}'
        " (leave out what a mechanic has no use for)"
    )
    system = (env or DEFAULT_ENV).render("planner.system.j2", examples=_examples(affordances))
    return [Message(role="system", content=system), Message(role="user", content=user)]


_INTENT_CLASSES = frozenset(("dialogue", "action", "movement", "examine", "meta"))
_MODES = frozenset(("freeroam", "encounter", "downtime"))


def _listed(value: Any) -> list[Any]:
    return value if isinstance(value, list) else [value] if isinstance(value, str | dict) else []


def _coerce_foes(value: Any) -> list[dict[str, Any]]:
    """The foes a model listed, each as a name, a count and a word; one without a name is left
    out, and a count that isn't a number from 1 up is one (D-152)."""
    out = []
    for f in _listed(value):
        f = {"name": f} if isinstance(f, str) else f
        if not isinstance(f, dict) or not isinstance(f.get("name"), str) or not f["name"].strip():
            continue
        n = f.get("count")
        n = int(n) if isinstance(n, str) and n.strip().isdecimal() else n
        out.append(
            {
                "name": f["name"],
                "count": min(MAX_FOE_COUNT, max(1, n)) if type(n) is int else 1,
                "threat": f["threat"] if isinstance(f.get("threat"), str) else "",
            }
        )
    return out[:MAX_FOES]


def _coerce_plan(data: dict[str, Any]) -> dict[str, Any]:
    """Salvage a near-miss planner output before validation. A small model (found live: gpt-4o-mini
    failing ~half of freeform beats) often emits an out-of-vocab `intent_class` ("conversation"),
    a stringified `mode_transition`, or a mechanics entry missing `affordance` — each of which trips
    a strict Literal/required-field and fails the WHOLE beat. The planner is a best-effort structure
    hint; the real enforcement is validate_plan + the mechanics gate, so coerce these rather than
    lose the beat. An unrecoverable value falls back to a safe default (the plan then simply invokes
    no mechanics)."""
    d = dict(data)
    if d.get("intent_class") not in _INTENT_CLASSES:
        d["intent_class"] = "action"
    mt = d.get("mode_transition")
    if not (isinstance(mt, dict) and mt.get("to") in _MODES):
        d["mode_transition"] = None
    mech = d.get("mechanics")
    d["mechanics"] = [
        # a foe is a few plain words or nothing (a null or a list is nothing)
        {
            **m,
            **{k: m[k] if isinstance(m.get(k), str) else "" for k in ("foe", "foe_threat")},
            "foes": _coerce_foes(m.get("foes")),
            "allies": [a for a in _listed(m.get("allies")) if isinstance(a, str) and a],
        }
        for m in (mech if isinstance(mech, list) else [])
        if isinstance(m, dict) and isinstance(m.get("affordance"), str) and m["affordance"]
    ]
    for key in ("targets", "speakers", "triggers", "suggestions"):
        v = d.get(key)
        d[key] = [v] if isinstance(v, str) else v if isinstance(v, list) else []
    return d


def parse_plan(raw: str) -> BeatPlan | None:
    """Parse a planner response into a validated BeatPlan, or None if unusable. Tolerant of a
    small model's near-misses (see _coerce_plan) — the planner's structure is advisory."""
    text = raw.strip()
    for candidate in (text, _slice_json_object(text)):
        if candidate is None:
            continue
        try:
            data = json.loads(candidate)
        except Exception:
            continue
        if not isinstance(data, dict):
            continue
        try:
            return BeatPlan.model_validate(_coerce_plan(data))
        except Exception:
            continue
    return None


def _slice_json_object(text: str) -> str | None:
    start, end = text.find("{"), text.rfind("}")
    return text[start : end + 1] if 0 <= start < end else None


def _is_actor_ref(ref: str) -> bool:
    return ref.startswith("a:") or ref.startswith("actor:")


def validate_plan(
    plan: BeatPlan, affordances: list[Affordance], known_actor_ids: set[str]
) -> list[str]:
    """Deterministic plan validation (docs/13). Returns a list of errors (empty = valid); a
    non-empty list drives a planner re-ask. Enforces the affordance-vocabulary fence, ACTOR
    existence, and D-21 trigger coverage. Scope (honest): only actor-typed refs are checked —
    there is no place/item registry yet, and docs/05's 'presupposed facts must not be false'
    check is deferred."""
    aff_by_id = {a.id: a for a in affordances}
    errors: list[str] = []

    for m in plan.mechanics:
        if m.affordance not in aff_by_id:
            errors.append(f"unknown affordance {m.affordance!r} (not declared by the ruleset)")
        for ref in (m.actor, m.target):
            if ref and _is_actor_ref(ref) and ref not in known_actor_ids:
                errors.append(f"mechanic references unknown actor {ref!r}")
        # one foe nobody knows is passed over while others stand (D-152); when that leaves nobody,
        # the attack would be told and never rolled
        lost = [f.name for f in m.foes if _is_actor_ref(f.name) and f.name not in known_actor_ids]
        if lost and len(lost) == len(m.foes) and not m.target and not m.foe.strip():
            errors.append(f"mechanic references unknown actor {lost[0]!r}")
    for t in plan.targets:
        if _is_actor_ref(t) and t not in known_actor_ids:
            errors.append(f"target references unknown actor {t!r}")

    # D-21: every trigger category the planner recognized must be invoked by some affordance.
    # ONLY the ruleset's DECLARED trigger vocabulary is governed — a small model routinely invents
    # non-mechanical categories ("social", "movement"; found live). Those can't dodge a check (no
    # affordance, no check), so ignoring them preserves D-21 for real triggers while not failing a
    # beat over the planner's mislabelling.
    declared = {t for a in affordances for t in a.trigger_categories}
    for trig in plan.triggers:
        if trig not in declared:
            continue
        if not any(
            trig in aff_by_id[m.affordance].trigger_categories
            for m in plan.mechanics
            if m.affordance in aff_by_id
        ):
            errors.append(f"intent triggers {trig!r} but no affordance invokes it (D-21)")

    return errors
