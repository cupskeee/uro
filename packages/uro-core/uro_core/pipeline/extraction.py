"""Extractor + validation gauntlet (docs/05, 12, 13).

The extractor turns generated prose into *proposed* world state; the gauntlet turns
proposals into committed events — or drops them.

Enforced by construction (structural — cannot be bypassed):
- Whitelist: the schema permits only actors, places, factions, threads, claims — and, via
  affiliations, `member_of`/`located_in` edges between them (D-50). The extractor is structurally
  incapable of proposing damage/death/loss events; every emergent entity is a benign CREATION.
  It may propose exactly three bounded mutations: resolving a live EMERGENT thread the narration
  settles (D-52), or one its author lets play end (D-162); recording an alias on a known actor
  (D-56); and retiring a fact the NARRATOR established when the narration changes it (D-70:
  `ClaimTruthChanged` to false; never an authored, mechanical, external or module fact). Never any
  other authored thread, never damage/death/loss or any
  other state change.
- Tier ceiling: the gauntlet always creates actors at T1.
- Role-noun guard (D-51): an actor is never MINTED from a description ("the guard" — all
  lowercase once its article is stripped); under D-50 it would become a name key every later
  guard merges into. An existing actor known by that alias still links.
- Player text isolation: the extractor is fed generated prose only, never the
  player's intent text (see engine._extract) — so a player cannot directly assert
  a claim into the extractor.

Enforced in code when the caller passes the beat's narration (the engine always does; a direct
`run_gauntlet` caller must pass `narration=`):
- Quoted speech is testimony (D-73): a claim labelled 'narrator' whose words come mostly from a
  character's quoted lines, and less than half from the narrator's own text, is recorded as
  `truth=unknown`, origin 'dialogue'. A lexical check of WHERE the words come from: it catches a
  character's lines relabelled as narration (a small model's habit), not a paraphrase. Only
  "…", “…” and «…» count as quotes, and a short title-case span ("The Drowned Rat") is a name, not
  speech; single-quoted speech (straight or curly) is read as the narrator's text, like
  reported speech.

Enforced by policy (correct as far as the extractor classifies honestly):
- Provenance: narrator-asserted → `truth=true`; a character's speech → `truth=unknown`
  plus a belief for the speaker (an NPC can lie without corrupting world truth). Reported speech
  without quote marks ("Mera says the Duke…") rests on the extractor's label.
- Contradiction: a proposed `truth=true` claim the extractor flags as contradicting
  an existing `truth=true` claim is downgraded to `unknown`.
- Flavor filter (docs/05 promotion rules): the prompt tells the extractor to leave
  sensory/atmospheric description out entirely; a claim it marks `durable=false` (or
  any that slips through) is dropped by the gauntlet — flavor never becomes canon.
  Real models over-extract atmosphere as fact without this (found in the first live run).
- Restatement (D-51): the extractor sees the KNOWN threads/claims and is told not to repeat
  them; a claim or thread that restates a known one EXACTLY (after normalizing case, spacing,
  and trailing punctuation) is dropped structurally. A reworded restatement still commits —
  only the prompt guards that (a similarity merge would risk fusing two distinct facts/plots).

Parsing salvages per ITEM (D-51): a null optional field takes its default and one malformed
item is dropped alone — it never discards the rest of the beat's extracted state.

NOT yet implemented (docs/13, deferred): evidence-span/consequence gating. The "a truth=true
claim must not merely restate a character's assertion" guard covers double-quoted speech only
(above);
otherwise `truth=true` rests on the extractor's provenance label, and a narrator that echoes a
player's words is a residual surface, mitigated only by the narrator being the trusted tier. Do
not read this as a hard security boundary.
"""

from __future__ import annotations

import json
import logging
import re
from typing import Any, Literal, NamedTuple

from pydantic import BaseModel, Field, field_validator

from uro_core.domain.events import (
    DomainEvent,
    NoticedCue,
    SceneTold,
    Truth,
    actor_created,
    actor_threat_noted,
    belief_changed,
    claim_recorded,
    claim_truth_changed,
    edge_added,
    entity_alias_added,
    faction_created,
    place_created,
    thread_created,
    thread_state_changed,
)
from uro_core.domain.extraction_policy import ExtractionPolicy
from uro_core.domain.ids import new_id
from uro_core.pipeline.prompts import DEFAULT_ENV, PromptEnv
from uro_core.pipeline.recall import RecallBundle
from uro_core.ports.projections import ProjectionQueries
from uro_core.providers.base import Message
from uro_core.rulesets.base import Cue, ThreatScale, read_threat, split_threat
from uro_core.timeline.models import ClaimView, ThreadView

logger = logging.getLogger(__name__)

_DEFAULT_BELIEF_CONFIDENCE = 0.8  # placeholder until belief-strength modeling


class ProposedActor(BaseModel):
    name: str
    role: str = ""
    member_of: str = ""  # a faction this actor belongs to (D-50; cascade-created if it's new)
    located_in: str = ""  # a place this actor is at (D-50; cascade-created if it's new)
    # D-112, D-116: how the prose shows a NEW person to size up, in one word of the bound
    # ruleset's own scale (`rulesets.base.ThreatScale`); the ruleset turns it into numbers if a
    # sheet is ever needed. Any other word, or a non-string, is dropped — never the person.
    threat: str = ""

    @field_validator("threat", mode="before")
    @classmethod
    def _any_threat(cls, v: object) -> str:
        return v if isinstance(v, str) else ""


class ProposedPlace(BaseModel):
    name: str
    description: str = ""
    parent: str = ""  # a larger place this sits inside (D-50; cascade-created if it's new)


class ProposedFaction(BaseModel):
    name: str
    description: str = ""


class ProposedThread(BaseModel):
    # the plot/conflict at stake — SOFT: never merged on similarity (two similar plots may
    # coexist); only an EXACT restatement of a known thread is dropped (D-51)
    stakes: str


class ProposedClaim(BaseModel):
    statement: str
    about: list[str] = Field(default_factory=list)
    provenance: Literal["narrator", "dialogue"] = "narrator"  # 'player' is not permitted
    speaker: str | None = None
    contradicts: list[str] = Field(default_factory=list)
    # known claims this narration CHANGES — the world moved on, the old fact is no longer true (a
    # seal broken, a door now open). D-70: only a fact the narrator itself established is retired.
    supersedes: list[str] = Field(default_factory=list)
    confidence: float | None = None
    durable: bool = True  # false = flavor/atmosphere; the gauntlet drops it (kept only as a
    #                       structural safety net — the prompt should keep flavor out entirely)


class ProposedCue(BaseModel):
    """A cue the extractor says the narration showed (D-122). Fenced by `noticed_cues`."""

    key: str
    text: str = ""
    count: int | None = None

    @field_validator("text", mode="before")
    @classmethod
    def _any_text(cls, v: object) -> str:
        return v if isinstance(v, str) else ""

    @field_validator("count", mode="before")
    @classmethod
    def _any_count(cls, v: object) -> int | None:
        return v if isinstance(v, int) and not isinstance(v, bool) else None


class ProposedScene(BaseModel):
    """Where the narration leaves the scene (D-145)."""

    place: str = ""
    present: list[str] = Field(default_factory=list)


class Extraction(BaseModel):
    actors: list[ProposedActor] = Field(default_factory=list)
    places: list[ProposedPlace] = Field(default_factory=list)  # emergent locations (D-49)
    factions: list[ProposedFaction] = Field(default_factory=list)  # emergent factions (D-50)
    threads: list[ProposedThread] = Field(default_factory=list)  # emergent plots (D-50; soft)
    claims: list[ProposedClaim] = Field(default_factory=list)
    # ids of KNOWN threads the narration SETTLES (D-52) — the gauntlet resolves only an active/
    # offered EMERGENT one, or one marked `ends_in_play` (D-162); other authored plots stay
    # under author/rule control.
    resolves: list[str] = Field(default_factory=list)
    # ids of KNOWN threads the narration brings into play (D-95): it changes no state, only notes
    # that the plot came up, so the pacing director can tell a quiet thread from a live one.
    develops: list[str] = Field(default_factory=list)
    # the bound ruleset's cues the narration showed happening to the acting character (D-122)
    cues: list[ProposedCue] = Field(default_factory=list)
    # what the player character might do next, given what was just told (D-128)
    suggestions: list[str] = Field(default_factory=list)
    synopsis: str = ""  # one sentence of what happened (D-146)
    scene: ProposedScene | None = None  # None: the model didn't say


_SYNOPSIS_CHARS = 300
_MAX_OTHERS = 6


def synopsis_of(extraction: Extraction) -> str:
    """The beat in a sentence, cut to length, for the story so far (D-146)."""
    text = " ".join(extraction.synopsis.split())
    if len(text) <= _SYNOPSIS_CHARS:
        return text
    return text[:_SYNOPSIS_CHARS].rsplit(" ", 1)[0] + "…"


async def scene_told(
    store: ProjectionQueries,
    branch_id: str,
    extraction: Extraction,
    events: list[DomainEvent],
    pc_actor_id: str,
    *,
    recall: RecallBundle,
    fighters: frozenset[str] = frozenset(),
) -> SceneTold | None:
    """The scene the narration ends in (D-145): the names the extractor gave, as the people and
    places the world knows, those this beat (`events`, what it commits) made included. Someone
    with no name stays as the few words the story has for them. Creates nothing.

    Every player reads this, so part of a name is only matched to someone or somewhere the story
    just named (`recall`) or made, never to an authored secret that shares a word, and the place
    is kept as told. A foe a fight made is who was fought and nobody else (D-51): only a beat of
    that fight (`fighters`) finds them by their words."""
    scene = extraction.scene
    if scene is None:
        return None
    rows = (await store.query_across([branch_id], ["actors"]))[branch_id]["actors"]
    past_foes = {r["actor_id"] for r in rows if r.get("provenance") == FOE_PROVENANCE} - fighters
    people: dict[str, list[str]] = {}
    for a in await store.list_actors(branch_id):
        if a.status != "dead" and a.actor_id not in past_foes:
            people[a.actor_id] = [a.name, *a.aliases]
    places = {p.place_id: p.name for p in await store.list_places(branch_id)}
    told = {a.actor_id for a in recall.actors} | {p.place_id for p in recall.places}
    for e in events:
        if e.event_type == "ActorCreated":
            people[e.payload["actor_id"]] = [e.payload["name"]]
            told.add(e.payload["actor_id"])
        elif e.event_type == "EntityAliasAdded" and e.payload["entity_id"] in people:
            people[e.payload["entity_id"]].append(e.payload["alias"])
        elif e.event_type == "PlaceCreated":
            places[e.payload["place_id"]] = e.payload["name"]
            told.add(e.payload["place_id"])
    parts = {i: [_name_parts(n) for n in names] for i, names in people.items() if i in told}
    present: list[str] = []
    others: list[str] = []
    for raw in scene.present:
        name = " ".join(raw.split())[:80]
        key = canonical_name(name)
        if not key or key in ("you", "player", "player character") or _is_placeholder(name):
            continue
        exact = [i for i, names in people.items() if key in map(canonical_name, names)]
        known = exact[0] if exact else None
        if known is None and not _not_a_person(name):
            known = _partial_match(_name_parts(name), parts)
        if known is None:
            others.append(name)
        elif known != pc_actor_id:
            present.append(known)
    where = " ".join(scene.place.split())[:120]
    if _is_placeholder(where):
        where = ""
    at = next((i for i, n in places.items() if canonical_name(n) == canonical_name(where)), None)
    if where and at is None and not _is_common_noun(where):
        near = {i: [_name_parts(n)] for i, n in places.items() if i in told}
        at = _partial_match(_name_parts(where), near)
    return SceneTold(
        place_id=at or "",
        place=where,
        present=list(dict.fromkeys(present)),
        others=list(dict.fromkeys(others))[:_MAX_OTHERS],
    )


_MAX_SUGGESTIONS = 4
_SUGGESTION_TEXT = 120


def offered_suggestions(extraction: Extraction) -> list[str]:
    """The next moves a beat offers (D-128), from what the extractor proposed after reading the
    narration: short lines, each once, no more than a few. Drop-only."""
    out: list[str] = []
    for raw in extraction.suggestions:
        text = " ".join(raw.split()) if isinstance(raw, str) else ""
        if (
            not text
            or len(text) > _SUGGESTION_TEXT
            or text.casefold() in {s.casefold() for s in out}
        ):
            continue
        out.append(text)
        if len(out) == _MAX_SUGGESTIONS:
            break
    return out


_MAX_CUES = 8  # a beat is a few sentences: more than this is a model listing, not noticing
_CUE_TEXT = 120


def noticed_cues(extraction: Extraction, declared: list[Cue]) -> list[NoticedCue]:
    """The cues a beat reports (D-122), from what the extractor proposed: only keys the ruleset
    declared, each (key, text) once, the text cut to a few words, a count kept only when it is a
    sane one, and no more than a handful. Drop-only, like the gauntlet: nothing is invented."""
    known = {c.key for c in declared}
    out: list[NoticedCue] = []
    seen: set[tuple[str, str]] = set()
    for cue in extraction.cues:
        text = " ".join(cue.text.split())[:_CUE_TEXT]
        mark = (cue.key, text.casefold())
        if cue.key not in known or mark in seen:
            continue
        seen.add(mark)
        count = cue.count if cue.count is not None and 1 <= cue.count <= 999 else None
        out.append(NoticedCue(key=cue.key, text=text, count=count))
        if len(out) == _MAX_CUES:
            break
    return out


# Entity-name canonicalization: fold case/whitespace and strip a leading article, so an actor
# extracted once as "the woman" and later mentioned as "woman" (or "The Duke"/"the Duke") resolves
# to ONE entity instead of splitting (found live). The `\s+` guards partial words ("another",
# "theater" are untouched). Mirrors the SQL in find_actor_by_name; kept safe/conservative —
# semantic matches ("hooded stranger" ≈ "stranger") are the embedding entity_index's job (OQ-3).
_ARTICLE_RE = re.compile(r"^(the|a|an)\s+")


def canonical_name(name: str) -> str:
    return _ARTICLE_RE.sub("", " ".join(name.strip().lower().split()))


def _name_token(name: str) -> str:
    return f"name:{canonical_name(name)}"


def _statement_key(text: str) -> str:
    """Exact-restatement key (D-51): case, inner whitespace, and trailing punctuation folded —
    "Tavi has a bracelet." == "tavi  has a bracelet" — but any change of WORDS is a new key."""
    return " ".join(text.lower().split()).rstrip(" .!?;:")


def _is_common_noun(name: str) -> bool:
    """A description, not a name (D-51): all-lowercase once a leading article is stripped —
    "the guard", "tallest hooded stranger", "the tavern". A capitalized title ("the Duke") reads as
    a name, and a script without letter case can't be judged, so both pass (`islower` needs a cased
    letter). Never minted as an actor (D-51), a place or a faction (live run, 2026-10-31)."""
    return re.sub(r"^(the|a|an)\s+", "", name.strip(), flags=re.IGNORECASE).islower()


def _is_role_phrase(name: str) -> bool:
    """A capitalized job title or description, as a PERSON's name (D-97): sentence case with no
    joining word and no possessive — "Operations supervisor", "Marsh brute". Modern and corporate
    settings capitalize titles, so the lowercase test alone let a role through as a person (the
    Halcyon Deep run). A name capitalizes its other words ("Teo Varga", "River raider Kolb"), joins
    them ("Ilka of Gullwater", "Sable the wizard"), or is a possessive that names one person
    ("Mira's mother", D-58); across every world played on the instance this split the extractor's
    41 minted names from its one minted title. People only: many languages write a PLACE's or a
    group's name in sentence case ("Красная площадь"), so places and factions keep the lowercase
    test. Like it, this reads letter case, so a script without case passes."""
    bare = re.sub(r"^(the|a|an)\s+", "", name.strip(), flags=re.IGNORECASE)
    words = bare.split()
    return (
        len(words) > 1
        and not any(w.lower() in _NAME_JOINERS for w in words)
        and not _POSSESSIVE.search(bare)
        and all(w.islower() for w in words[1:])
    )


def _not_a_person(name: str) -> bool:
    """Never mint (or partly link) a person from this: a description, or a capitalized role."""
    return _is_common_noun(name) or _is_role_phrase(name)


# What a model writes for a field it has nothing for — never a name, a place, or a role. Live, a
# `"located_in": "unknown"` became a place called "unknown" and Mera was moved into it (2026-10-31).
_PLACEHOLDERS = frozenset(
    {"unknown", "none", "n/a", "na", "null", "nil", "unnamed", "unspecified", "tbd"}
    | {"nowhere", "somewhere", "anywhere", "elsewhere", "various"}
)


# What a foe a fight made carries as its provenance (D-127). Such an actor is who was fought and
# nobody else: the gauntlet never links a later person of the same words to it (D-51).
FOE_PROVENANCE = "foe"


def is_placeholder(text: str) -> bool:
    """Whether a model's text names nothing ("unknown", "n/a", no letter or digit at all)."""
    return _is_placeholder(text)


def _is_placeholder(text: str) -> bool:
    key = canonical_name(text)
    return key in _PLACEHOLDERS or not any(ch.isalnum() for ch in key)


# Partial-name resolution (D-56, tightened by D-58): articles carry no identity anywhere; a personal
# honorific only does as a LEADING title ("Brother Aldo" is a title, "Aldo's brother" a relation).
# Organisation words ("House", "Order") and "Old"/"Young" are KEPT — they ARE identity ("Iron Order"
# vs "Iron Fist"; "Old Weck" vs "Young Weck").
_ARTICLES = frozenset({"the", "a", "an", "of"})
_HONORIFICS = frozenset(
    {
        "ser",
        "sir",
        "lady",
        "lord",
        "dame",
        "brother",
        "sister",
        "father",
        "mother",
        "master",
        "mistress",
        "captain",
        "doc",
        "doctor",
    }
)
# a possessive ("Mira's", "Thomas'") — straight or curly apostrophe (models emit both)
_POSSESSIVE = re.compile("[^\\W\\d_]['\u2019]s\\b|s['\u2019](?=\\s|$)", re.IGNORECASE)

# Quoted-speech grounding (a narrator claim must come from the narrator's own words). A tiny stop
# list and a crude suffix strip are enough: the test is which part of the narration the claim's
# content words come from, not what they mean.
_STOPWORD_TEXT = """a an the and or but of to in on at by for with from into onto as is are was
were be been being has have had do does did it its this that these those there their they them he
she his her him you your i we our us not no so if then than too very just only still now all any
some each every one who whom whose which what when where why how out up down over under again more
most such own same can will would should could may might must shall about after before while
because until against between through during without within"""
_STOPWORDS = frozenset(_STOPWORD_TEXT.split())
_OPEN_CLOSE = {"\u201c": "\u201d", "\u00ab": "\u00bb"}  # “…”, «…» ("…" toggles)


def _content_words(text: str) -> set[str]:
    out = set()
    for w in re.findall(r"[a-z]+(?:'[a-z]+)?", text.lower().replace("\u2019", "'")):
        w = re.sub(r"'s$", "", w)
        if w in _STOPWORDS or len(w) < 3:
            continue
        for suffix in ("ing", "ed", "es", "s"):
            if w.endswith(suffix) and len(w) - len(suffix) >= 3:
                w = w[: -len(suffix)]
                break
        out.add(w)
    return out


_NAME_JOINERS = frozenset({"the", "of", "and", "a", "an", "de", "du", "la", "le", "von", "van"})


def _is_utterance(span: str) -> bool:
    """A quoted span that reads as someone speaking. A short one in title case with no `!` or `?`
    is a name, a title or an epithet — "The Drowned Rat", "the Butcher of Vel." — and stays
    narration (review: such names turned the narrator's own facts into testimony); "The Duke means
    war." has lowercase words, so it is speech."""
    words = span.split()
    if not words:
        return False
    if len(words) > 5 or any(ch in span for ch in "!?"):
        return True
    return not all(
        w[:1].isupper() or not w[:1].isalpha() or w.strip(",.;:").lower() in _NAME_JOINERS
        for w in words
    )


def _split_speech(narration: str) -> tuple[str, str]:
    """(the narrator's own text, the quoted speech). A quote left open at a line break closes there
    when a blank line follows or the next line opens a quote (speech running over paragraphs), and
    otherwise continues onto the next line (a wrapped quote) — so neither case inverts the text
    after it. A `"` right after a digit is an inch mark, not a quote."""
    told: list[str] = []
    said: list[str] = []
    closer: str | None = None
    span: list[str] = []

    def close() -> None:
        text = "".join(span)
        (said if _is_utterance(text) else told).append(f" {text} ")
        span.clear()

    for i, ch in enumerate(narration):
        prev = narration[i - 1] if i else ""
        if ch == "\n" and closer is not None:
            ahead = re.match(r"[ \t]*(\n)?\s*(.?)", narration[i + 1 :])
            if ahead and (ahead.group(1) or ahead.group(2) in ('"', *_OPEN_CLOSE)):
                close()
                closer = None
                told.append(ch)
            else:
                span.append(" ")
        elif closer is None:
            if ch in _OPEN_CLOSE or (ch == '"' and not prev.isdigit()):
                closer = _OPEN_CLOSE.get(ch, '"')
            else:
                told.append(ch)
        elif ch == closer:
            close()
            closer = None
        else:
            span.append(ch)
    if closer is not None:  # an unclosed quote runs to the end of the narration
        close()
    return "".join(told), "".join(said)


def _spoken_not_narrated(statement: str, narration: str) -> bool:
    """True when a claim's words come mostly from a character's quoted speech and the narrator's
    own text supports less than half of them: then it is testimony, whatever provenance the
    extractor gave it. A narrator who confirms a shout in other words keeps the fact (review: "The
    seal is broken!" + "the vault seal has cracked apart": the change must still retire the old
    "sealed" fact)."""
    words = _content_words(statement)
    if not words:
        return False
    told, said = _split_speech(narration)
    in_told = len(words & _content_words(told)) / len(words)
    in_said = len(words & _content_words(said)) / len(words)
    return in_said >= 0.5 and in_told < 0.5


class _Name(NamedTuple):
    words: frozenset[str]  # the distinctive words
    titles: frozenset[str]  # the leading honorifics


def _name_parts(name: str) -> _Name:
    """A name's distinctive words and leading titles: "Ser Aldren Voss" → ({aldren, voss}, {ser}),
    "the Veyrs" → ({veyr}, {}) — articles dropped, a trailing plural folded."""
    words: set[str] = set()
    titles: set[str] = set()
    leading = True
    for w in re.findall(r"[^\W\d_]+", name.lower()):  # letter runs, any script
        if len(w) < 2 or w in _ARTICLES:
            continue
        if leading and w in _HONORIFICS:
            titles.add(w)
            continue
        leading = False
        words.add(w[:-1] if len(w) > 3 and w.endswith("s") and not w.endswith("ss") else w)
    return _Name(frozenset(words), frozenset(titles))


def _partial_match(mention: _Name, index: dict[str, list[_Name]]) -> str | None:
    """The ONE known entity whose name (or alias) words CONTAIN the mention's — "Aldren" →
    "Ser Aldren Voss" — and whose title, if both have one, agrees; None if there is none OR several.
    Subset direction only (D-58): a mention that ADDS words ("Vel Market", "Tobin's wife") names
    something else, so it never links to the shorter name."""
    if not mention.words:
        return None

    def fits(known: _Name) -> bool:
        if not known.words or not mention.words <= known.words:
            return False
        # different titles name different people ("Lady Crowe" is not "Lord Haldane Crowe")
        return not (mention.titles and known.titles and not mention.titles & known.titles)

    hits = {eid for eid, names in index.items() if any(fits(n) for n in names)}
    return next(iter(hits)) if len(hits) == 1 else None


def _claims_fail_closed(items: Any) -> Any:
    """A null on a claim's TRUST fields never takes the trusting default (D-58): a null `provenance`
    means the extractor didn't say whose words these are — dialogue if a speaker is named, else the
    claim is dropped — and a null `durable` means not durable. Defaults stay for keys left out."""
    if not isinstance(items, list):
        return items
    out = []
    for item in items:
        if isinstance(item, dict):
            if "provenance" in item and item["provenance"] is None:
                if not item.get("speaker"):
                    logger.warning("extractor: dropped a claim with no provenance: %.200r", item)
                    continue
                item = {**item, "provenance": "dialogue"}
            if "durable" in item and item["durable"] is None:
                item = {**item, "durable": False}
        out.append(item)
    return out


def build_extractor_messages(
    recall: RecallBundle,
    narration: str,
    *,
    env: PromptEnv | None = None,
    threat: ThreatScale | None = None,
    cues: list[Cue] | None = None,
) -> list[Message]:
    """`threat` is the bound ruleset's scale (D-116): with one, the prompt asks for a word of it
    for a new person; with none (no ruleset, or one that sizes nobody up) it doesn't ask. `cues`
    are the bound ruleset's (D-122): with any, the prompt asks which the narration showed."""
    known_actors = "\n".join(f"- {a.name} [{a.actor_id}]" for a in recall.actors) or "(none known)"
    known_places = "\n".join(f"- {p.name} [{p.place_id}]" for p in recall.places) or "(none)"
    known_factions = "\n".join(f"- {f.name} [{f.faction_id}]" for f in recall.factions) or "(none)"
    # Live play showed the extractor re-proposing the SAME plot every beat ("something beneath
    # the canoe", 8 times) because it never saw which threads already existed (D-51).
    known_threads = (
        "\n".join(f"- [{t.thread_id}] {t.stakes}" for t in recall.active_threads) or "(none)"
    )
    # What the characters on stage already BELIEVE is known too: the narrator is shown it (the war
    # story's rumor channel), so a retelling must read as old news here, or it becomes a fresh claim
    # its teller "believes" outright. So are the latest claims, whatever their subject, so a
    # reworded repeat of something said a beat ago reads as old news (live run, 2026-10-31).
    # One line per statement: a rule may record the same rumor on every trigger (review).
    shown: dict[tuple[str, str], ClaimView] = {}
    for c in [*recall.claims, *recall.belief_claims, *recall.recent_claims]:
        shown.setdefault((c.statement, c.truth), c)
    known_claims = (
        "\n".join(f"- [{c.claim_id}] ({c.truth}) {c.statement}" for c in shown.values()) or "(none)"
    )
    user = (
        f"KNOWN ACTORS:\n{known_actors}\n\nKNOWN PLACES:\n{known_places}\n\n"
        f"KNOWN FACTIONS:\n{known_factions}\n\nKNOWN THREADS:\n{known_threads}\n\n"
        f"KNOWN CLAIMS:\n{known_claims}\n\nNARRATION:\n{narration}\n\n"
        "Return JSON (omit any key you have no value for — never null): {"
        '"actors": [{"name", "role", "member_of": faction name (optional), '
        '"located_in": place name (optional)}], '
        '"places": [{"name", "description", "parent": larger place name (optional)}], '
        '"factions": [{"name", "description"}], "threads": [{"stakes"}], '
        '"resolves": [ids of KNOWN THREADS this narration settles], '
        '"develops": [ids of KNOWN THREADS this narration brings into play], '
        '"claims": [{"statement", "about": [names], "provenance": "narrator"|"dialogue", '
        '"speaker": name (dialogue only), "contradicts": [known claim ids], '
        '"supersedes": [known claim ids this narration CHANGES], '
        '"durable": false for any passing moment, gesture, mood, or sensation / true for a '
        "lasting fact, or news or a plan a character reports, "
        '"confidence": 0..1, how sure the SPEAKER sounds}]'
        + (
            ', "cues": [{"key": one of the CUES, "text": what it was about in a few words '
            'of the prose, "count": a number only if the prose states one}]'
            if cues
            else ""
        )
        + ', "suggestions": [two to four short things the PLAYER CHARACTER might do next, each a '
        "few words starting with a verb, that fit where this narration LEAVES them: nothing "
        "already done, nothing the narration just made impossible, nothing they no longer have], "
        '"synopsis": one sentence of what happened, '
        '"scene": {"place": where the player character is at the end, "present": [who is there '
        "with them]}}\n\n"
        "LAST CHECK before you answer: delete every claim that only describes THIS moment — what "
        "someone does, sees, hears or feels right now (a gesture, a sound, light, weather, a "
        "smell, a mood, a comparison). Keep a claim if it would still be true and worth knowing a "
        "month from now: who someone is, what they own or know, a place's lasting state, an "
        "injury, a change that stays. NEVER delete NEW news, a rumor, a warning or a plan a "
        "character reports: those are dialogue claims. (A character retelling a KNOWN CLAIM is "
        "still a restatement — leave that out.)"
    )
    system = (env or DEFAULT_ENV).render(
        "extractor.system.j2",
        threat_words=list(threat.words) if threat else [],
        threat_kinds=list(threat.kinds) if threat else [],
        threat_measures=threat.measures if threat else "",
        threat_examples=threat.examples if threat else "",
        cues=[c.model_dump() for c in cues or []],
    )
    return [
        Message(role="system", content=system),
        Message(role="user", content=user),
    ]


def parse_extraction(raw: str) -> Extraction | None:
    """Parse an extractor response into a validated Extraction, or None if it holds no JSON
    object (the engine re-asks on None).

    Salvages per ITEM (D-51): validating the whole object at once let ONE bad field — a
    `"member_of": null` a model writes for an "(optional)" key — silently discard every actor,
    place, and claim in the beat. Now a null takes the field's default and a malformed item is
    dropped on its own (logged), so the rest of the beat's state survives.
    """
    text = raw.strip()
    for candidate in (text, _slice_json_object(text)):
        if candidate is None:
            continue
        # Best-effort parse: a bad extraction must never crash the beat and lose the
        # narration (JSONDecodeError, RecursionError on deep nesting, …).
        try:
            data = json.loads(candidate)
        except Exception:
            continue
        if isinstance(data, dict):
            return Extraction(
                actors=_salvage(data, "actors", ProposedActor),
                places=_salvage(data, "places", ProposedPlace),
                factions=_salvage(data, "factions", ProposedFaction),
                threads=_salvage(data, "threads", ProposedThread),
                claims=_salvage(
                    {"claims": _claims_fail_closed(data.get("claims"))}, "claims", ProposedClaim
                ),
                resolves=_salvage_ids(data, "resolves"),
                develops=_salvage_ids(data, "develops"),
                cues=_salvage(data, "cues", ProposedCue),
                suggestions=[s for s in (data.get("suggestions") or []) if isinstance(s, str)][:8]
                if isinstance(data.get("suggestions"), list)
                else [],
                synopsis=data["synopsis"] if isinstance(data.get("synopsis"), str) else "",
                scene=_scene(data.get("scene")),
            )
    return None


def _scene(raw: Any) -> ProposedScene | None:
    """The scene as given; None when it isn't one, so an absent answer never reads as nobody."""
    if not isinstance(raw, dict) or not isinstance(raw.get("present"), list):
        return None
    place = raw.get("place")
    return ProposedScene(
        place=place if isinstance(place, str) else "",
        present=[p for p in raw["present"] if isinstance(p, str)],
    )


def _salvage[M: BaseModel](data: dict[str, Any], key: str, model: type[M]) -> list[M]:
    """Validate `data[key]` item by item: nulls fall back to defaults, a bad item is dropped."""
    raw_items = data.get(key)
    if raw_items is None:
        return []
    if not isinstance(raw_items, list):
        logger.warning("extractor: '%s' is not a list; ignored", key)
        return []
    kept: list[M] = []
    for item in raw_items:
        if isinstance(item, dict):  # a null means "no value" — let the field default apply
            item = {
                k: [x for x in v if x is not None] if isinstance(v, list) else v
                for k, v in item.items()
                if v is not None
            }
        try:
            kept.append(model.model_validate(item))
        except Exception:  # ValidationError, or anything odd — a bad item never crashes the beat
            # what was dropped, not just how many — so a lost fact can be diagnosed later
            logger.warning("extractor: dropped a malformed '%s' item: %.200r", key, item)
    return kept


def _salvage_ids(data: dict[str, Any], key: str) -> list[str]:
    """`data[key]` as a list of id strings — anything else in it is dropped (D-52)."""
    raw = data.get(key)
    return [r for r in raw if isinstance(r, str)] if isinstance(raw, list) else []


def _slice_json_object(text: str) -> str | None:
    start, end = text.find("{"), text.rfind("}")
    return text[start : end + 1] if 0 <= start < end else None


def touched_threads(
    extraction: Extraction, threads: list[ThreadView], events: list[DomainEvent]
) -> list[str]:
    """The live threads a beat brought into play (D-95), for its BeatResolved: the KNOWN live
    threads the extractor says it developed or resolved (an unknown id is dropped), and every
    thread its own events created or resolved. Order kept, no repeats."""
    live = {t.thread_id for t in threads if t.state in ("active", "offered")}
    ids = [tid for tid in [*extraction.develops, *extraction.resolves] if tid in live]
    for e in events:
        if e.event_type in ("ThreadCreated", "ThreadStateChanged"):
            ids.append(e.payload["thread_id"])
    return list(dict.fromkeys(ids))


async def run_gauntlet(
    store: ProjectionQueries,
    branch_id: str,
    extraction: Extraction,
    *,
    policy: ExtractionPolicy | None = None,
    narration: str | None = None,
    threat_words: tuple[str, ...] = (),
    threat_kinds: tuple[str, ...] = (),
) -> list[DomainEvent]:
    """Validate proposals into committable events (docs/13). Downgrade-or-drop only.

    `threat_words` is the bound ruleset's threat scale (D-116): a proposed `threat` is kept only
    when it is one of them, or one of its `threat_kinds`, or a word and a kind (D-163), so with no
    scale no word is ever recorded.

    `narration` (the prose the claims were extracted from) lets the gauntlet check provenance: a
    claim labelled 'narrator' whose words come from a character's quoted speech is recorded as
    testimony (`truth=unknown`, origin 'dialogue') — a small model labels a character's lines as
    the narrator's, which made rumors canon (2026-11-01 replays).

    `policy` gates which EMERGENT categories may be created (D-49) — a disabled category is silently
    skipped (structural: the extractor may propose it, but nothing commits).

    Emergent world is RELATIONAL (D-50): an actor carries its affiliations (a faction it's
    `member_of`, a place it's `located_in`). Resolving an actor CASCADE-creates the faction/place if
    they don't exist and wires the `member_of`/`located_in` edges; a place carries a `parent`
    (`located_in`) the same way. Identity is (name + faction), so two same-named actors of
    DIFFERENT houses stay DISTINCT — a soft, relationship-aware dedup, not a blunt name-merge (an
    affiliation the proposal states but an existing same-name actor lacks just ENRICHES that actor).
    A place is not identity (D-68, narrowing D-50): a person seen somewhere new is the same person.
    Factions dedup by name; threads never merge on similarity (two similar plots may legitimately
    coexist) — only an EXACT restatement of an existing thread is dropped (D-51).

    Claims (D-51): one whose wording (`_statement_key`), subjects, AND truth all match an existing
    claim is a restatement and commits nothing new — a dialogue restatement still records the
    speaker's belief, in the EXISTING claim. A narrator confirming a rumor differs in truth, so it
    still commits.
    """
    policy = policy or ExtractionPolicy()
    events: list[DomainEvent] = []

    # Pre-load existing entities once (branches are small) for cross-beat resolution + dedup.
    places = await store.list_places(branch_id)
    factions = await store.list_factions(branch_id)
    places_by_key = {canonical_name(p.name): p.place_id for p in places}
    factions_by_key = {canonical_name(f.name): f.faction_id for f in factions}
    # D-56 partial-name indices: entity id → the word sets of its name (+ aliases)
    place_words = {p.place_id: [_name_parts(p.name)] for p in places}
    faction_words = {f.faction_id: [_name_parts(f.name)] for f in factions}
    actor_words: dict[str, list[_Name]] = {}
    actors_by_key: dict[str, list[str]] = {}  # canonical name OR alias → actor ids (may be several)
    # actors who may still take a danger word: known, not a player character, and with none yet
    actor_rows = (await store.query_across([branch_id], ["actors"]))[branch_id]["actors"]
    noted = {r["actor_id"]: r["threat"] for r in actor_rows if r["role"] != "pc"}
    foes = {r["actor_id"] for r in actor_rows if r.get("provenance") == FOE_PROVENANCE}
    for a in await store.list_actors(branch_id):
        if a.actor_id in foes:
            # A foe a fight made is named by a role ("the guard"). Indexed, every later guard the
            # prose mentions would be linked to it and hand it their faction and place (D-51).
            continue
        # Index by name AND aliases — a pack-authored "Mera" [alias "the barkeep"] must resolve when
        # later mentioned only by the alias, or she'd split into a duplicate (review HIGH; the
        # relational rewrite dropped find_actor_by_name, which matched aliases).
        for k in {canonical_name(a.name), *(canonical_name(al) for al in a.aliases)}:
            if k:
                actors_by_key.setdefault(k, []).append(a.actor_id)
        actor_words[a.actor_id] = [_name_parts(n) for n in (a.name, *a.aliases)]
    aff: dict[str, dict[str, str]] = {}  # actor_id → {"member_of"|"located_in": dst id}
    for e in await store.list_edges(branch_id):
        if e.rel_type in ("member_of", "located_in"):
            aff.setdefault(e.src, {})[e.rel_type] = e.dst
    name_to_ref: dict[str, str] = {}  # canonical actor name (this beat) → id, for claim subjects

    def resolve_faction(name: str, *, description: str = "") -> str | None:
        key = canonical_name(name)
        if not key:
            return None
        if not key or _is_placeholder(name):
            return None
        if key in factions_by_key:
            return factions_by_key[key]
        known = _partial_match(_name_parts(name), faction_words)  # D-56: "the Veyrs" → House Veyr
        if known is not None:
            factions_by_key[key] = known
            return known
        # a new faction needs a NAME: "the guild" may link to a known one above, never mint
        if not policy.extract_factions or _is_common_noun(name):
            return None
        fid = f"f:{new_id()}"
        events.append(
            faction_created(
                faction_id=fid,
                name=name.strip(),
                description=description.strip(),
                provenance="emergent",  # made in play, like an extracted thread
            )
        )
        factions_by_key[key] = fid
        faction_words[fid] = [_name_parts(name)]
        return fid

    def resolve_place(name: str, *, description: str = "", parent: str = "") -> str | None:
        key = canonical_name(name)
        if not key:
            return None
        if not key or _is_placeholder(name):
            return None
        if key in places_by_key:
            return places_by_key[key]
        known = _partial_match(_name_parts(name), place_words)  # "the Lantern" → Gilded Lantern
        if known is not None:
            places_by_key[key] = known
            return known
        # a new place needs a NAME: "the tavern" may link to a known one above, never mint
        if not policy.extract_places or _is_common_noun(name):
            return None
        pid = f"p:{new_id()}"
        events.append(
            place_created(
                place_id=pid,
                name=name.strip(),
                description=description.strip(),
                provenance="emergent",
            )
        )
        places_by_key[key] = pid
        place_words[pid] = [_name_parts(name)]
        if parent.strip():  # cascade the containing place + a located_in edge
            parent_id = resolve_place(parent)
            if parent_id is not None and parent_id != pid:
                events.append(edge_added(src=pid, rel_type="located_in", dst=parent_id))
        return pid

    def _note_threat(actor_id: str, threat: str) -> None:
        # A known person described after they were named (live pass: "Halvard Brenn" one beat, "the
        # hulking veteran in battered plate" the next): the first danger word shown is recorded.
        # A kind and a word may come apart too ("the ogre Grusk", and later how deadly): what is
        # missing is filled in beside what was first noted, which stands (D-163).
        was = noted.get(actor_id)
        new = read_threat(threat, threat_words, threat_kinds)
        if was is None or not new or not policy.extract_actors:
            return
        (word, kind), (more_word, more_kind) = (
            split_threat(ThreatScale(words=threat_words, measures="", kinds=threat_kinds), t)
            for t in (was, new)
        )
        if was and not (word or kind):
            return  # another game's word: it stands
        both = f"{word or more_word} {kind or more_kind}".strip()
        if both != was:
            noted[actor_id] = both
            events.append(actor_threat_noted(actor_id=actor_id, threat=both))

    def _enrich(actor_id: str, rel: str, dst: str | None) -> None:
        # Attach an affiliation the proposal states but the (linked) actor lacks — graph enrichment.
        if dst is not None and aff.get(actor_id, {}).get(rel) is None:
            events.append(edge_added(src=actor_id, rel_type=rel, dst=dst))
            aff.setdefault(actor_id, {})[rel] = dst

    def resolve_actor(
        name: str, *, role: str = "", member_of: str = "", located_in: str = "", threat: str = ""
    ) -> str | None:
        key = canonical_name(name)
        if not key or _is_placeholder(name):
            return None
        role = "" if _is_placeholder(role) else role
        # Gate affiliation resolution by the target policy AT THE CALL SITE, so a disabled
        # category wires NO edge even to a PRE-EXISTING faction/place (resolve_* returns an existing
        # id before its own gate; without this, factions-off still member_of'd an authored — C1).
        fid = (
            resolve_faction(member_of) if (member_of.strip() and policy.extract_factions) else None
        )
        pid = resolve_place(located_in) if (located_in.strip() and policy.extract_places) else None
        # Relationship-aware dedup: link to a same-name actor whose FACTION doesn't conflict (None =
        # unknown = compatible); a same-name actor of a different house is DISTINCT. A place is
        # not identity (D-68): people move, and live the Duke was split in two for being "in the
        # Brinehouse" (inside Vel, where he is authored). A new place is recorded only if the
        # actor had none — the extractor can't remove an edge, so it never records a move.
        # Among namesakes whose factions agree, a stated place still picks the one who is THERE (a
        # tie-break, not identity — review: "Tobin, in Hollow" linked the first Tobin listed).
        compatible = [
            c
            for c in actors_by_key.get(key, [])
            if fid is None or aff.get(c, {}).get("member_of") in (None, fid)
        ]
        if compatible:
            here = [
                c for c in compatible if pid is not None and aff.get(c, {}).get("located_in") == pid
            ]
            cand = (here or compatible)[0]
            _enrich(cand, "member_of", fid)
            _enrich(cand, "located_in", pid)
            _note_threat(cand, threat)
            name_to_ref[key] = cand
            return cand
        # D-56: no actor has this exact name — a PARTIAL name ("Aldren", "Captain Tobin") links to
        # the ONE known actor whose name words contain it, if factions agree (D-68), and records the
        # mention as an alias. Never for a role noun, and never when an exact name exists (a
        # same-name actor of a different house is distinct — D-50 — not a partial match).
        partial = (
            None
            if key in actors_by_key or _not_a_person(name) or _POSSESSIVE.search(name)
            else _partial_match(_name_parts(name), actor_words)
        )
        if partial is not None:
            ca = aff.get(partial, {})
            if fid is None or ca.get("member_of") in (None, fid):
                events.append(entity_alias_added(entity_id=partial, alias=name.strip()))
                actors_by_key[key] = [partial]
                actor_words[partial].append(_name_parts(name))
                _enrich(partial, "member_of", fid)
                _enrich(partial, "located_in", pid)
                _note_threat(partial, threat)
                name_to_ref[key] = partial
                return partial
        if not policy.extract_actors:
            return None
        # D-51: never MINT an identity from a role ("the guard") — under D-50 it becomes a name key
        # every later guard merges into, collecting their affiliations. Linking above is unaffected,
        # so an existing actor known by that alias still resolves; facts about the figure still
        # record as claims (subject = a name token), but an unnamed speaker gets no belief.
        if _not_a_person(name):
            return None
        aid = f"a:{new_id()}"
        events.append(
            actor_created(
                actor_id=aid,
                name=name.strip(),
                tier=1,
                role=role.strip(),
                provenance="emergent",
                threat=read_threat(threat, threat_words, threat_kinds),
            )
        )
        actors_by_key.setdefault(key, []).append(aid)
        actor_words[aid] = [_name_parts(name)]
        name_to_ref[key] = aid
        _enrich(aid, "member_of", fid)
        _enrich(aid, "located_in", pid)
        return aid

    def link_actor(name: str) -> str | None:
        # Resolve a claim SUBJECT to an existing actor (this beat or prior) — never creates.
        key = canonical_name(name)
        if not key:
            return None
        if key in name_to_ref:
            return name_to_ref[key]
        ids = actors_by_key.get(key)
        if ids:
            return ids[0]
        if _not_a_person(name) or _POSSESSIVE.search(name):  # "Mira's mother" is not Mira (D-58)
            return None
        return _partial_match(_name_parts(name), actor_words)

    for pa in extraction.actors:
        resolve_actor(
            pa.name,
            role=pa.role,
            member_of=pa.member_of,
            located_in=pa.located_in,
            threat=pa.threat,
        )
    for pp in extraction.places:
        resolve_place(pp.name, description=pp.description, parent=pp.parent)
    for pf in extraction.factions:
        resolve_faction(pf.name, description=pf.description)
    if policy.extract_threads:
        threads = await store.list_threads(branch_id)
        # Only LIVE threads (D-58): a plot that ended may legitimately recur in the same words.
        known_stakes = {
            _statement_key(t.stakes) for t in threads if t.state not in ("resolved", "dead")
        }
        for pt in extraction.threads:
            stakes = pt.stakes.strip()
            if stakes and _statement_key(stakes) not in known_stakes:
                known_stakes.add(_statement_key(stakes))  # a same-beat repeat collapses too
                events.append(
                    thread_created(
                        thread_id=f"t:{new_id()}",
                        stakes=stakes,
                        state="active",
                        provenance="emergent",
                    )
                )
        # Resolution from play (D-52): the one MUTATION the extractor may propose — a KNOWN thread
        # the narration settles goes to `resolved`. Only an EMERGENT thread (play made it, play may
        # end it) that is still live; an authored plot can drive pack rules (`thread_state`
        # conditions), so its lifecycle stays with the author and the Reaction Layer, unless the
        # author said the story may settle it (`ends_in_play`, D-162).
        may_end = {
            t.thread_id: t.state
            for t in threads
            if (t.provenance == "emergent" or t.ends_in_play) and t.state in ("active", "offered")
        }
        for tid in dict.fromkeys(extraction.resolves):  # dedup, keep order
            if tid in may_end:
                events.append(
                    thread_state_changed(
                        thread_id=tid, to_state="resolved", from_state=may_end[tid]
                    )
                )

    if not policy.extract_claims:
        return (
            events  # claims/beliefs disabled → the entity graph only (the engine disclaims recall)
        )

    # Each claim's provenance, settled once: a 'narrator' claim made of a character's quoted
    # speech is the character's (D-73). Both loops below use it, so a speaker the check reveals is
    # pre-minted like any other (review: it was minted only when its claim came up).
    origins = [
        "dialogue"
        if pc.provenance == "narrator"
        and narration
        and _spoken_not_narrated(pc.statement.strip(), narration)
        else pc.provenance
        for pc in extraction.claims
    ]

    # Pre-mint dialogue speakers so a claim *about* a speaker links to the same actor_id the belief
    # uses, not a divergent name-token.
    for pc, origin in zip(extraction.claims, origins, strict=True):
        if pc.durable and origin == "dialogue" and pc.speaker and pc.speaker.strip():
            resolve_actor(pc.speaker)

    # Restatement guard (D-51): live play re-proposed a KNOWN claim verbatim, beat after beat
    # ("Tavi has a bracelet.", 4 times) — it was in KNOWN CLAIMS and repeated anyway.
    # Module rumors (origin=module) are left out (D-58): an in-world claim must never be absorbed
    # into one — `expire_claims` can retract a module rumor, and would take the claim with it.
    claim_ids: dict[tuple[str, frozenset[str], str], str] = {
        (_statement_key(c.statement), frozenset(c.subject_refs), c.truth): c.claim_id
        for c in await store.list_claims(branch_id)
        if c.origin != "module"
    }
    believed: dict[str, set[str]] = {}  # actor → claim ids they already hold a belief in

    async def holds(actor_id: str, claim_id: str) -> bool:
        if actor_id not in believed:
            believed[actor_id] = {b.claim_id for b in await store.beliefs_of(branch_id, actor_id)}
        return claim_id in believed[actor_id]

    retired: set[str] = set()  # facts superseded this beat (D-70)
    for pc, origin in zip(extraction.claims, origins, strict=True):
        if not pc.durable:
            continue  # flavor / atmosphere — not canon (docs/05 promotion rules)
        statement = pc.statement.strip()
        if not statement:
            continue
        subject_refs = [(link_actor(s) or _name_token(s)) for s in pc.about if s.strip()]
        truth: Truth = "true" if origin == "narrator" else "unknown"  # a character's: testimony
        if truth == "true":
            # A CHANGE of state (D-70): the narrator says the world moved on ("the seal snaps").
            # Only a fact the narrator itself established in play is retired; authored, mechanical,
            # external and module facts are protected, so superseding one is treated like
            # contradicting it. Before, the old fact always won and the world couldn't change.
            # The new claim's truth is settled FIRST: only a claim that stays true retires anything
            # (review: a downgraded claim retired the old fact anyway, leaving nothing true).
            to_retire: list[str] = []
            for cid in pc.supersedes:
                old = await store.get_claim(branch_id, cid)
                if old is None or old.truth != "true" or cid in retired:
                    continue
                if old.origin == "narrator":
                    to_retire.append(cid)
                else:
                    truth = "unknown"  # a protected fact: can't hold two contradictory truths
            for cid in pc.contradicts:
                if cid in retired or cid in to_retire:
                    continue  # (a model may list a changed fact in both)
                existing = await store.get_claim(branch_id, cid)
                if existing is not None and existing.truth == "true":
                    truth = "unknown"  # can't hold two contradictory truths
                    break
            if truth == "true":
                for cid in to_retire:
                    events.append(
                        claim_truth_changed(claim_id=cid, truth="false", cause="superseded")
                    )
                    retired.add(cid)

        key = (_statement_key(statement), frozenset(subject_refs), truth)
        existing_id = claim_ids.get(key)
        if existing_id is None and truth == "unknown":
            # A character repeating an established FACT (D-58): their belief attaches to the fact,
            # rather than a duplicate unknown-truth claim of the same words.
            existing_id = claim_ids.get((key[0], key[1], "true"))
        if existing_id in retired:
            existing_id = None  # retired this beat: no longer a fact to restate onto (review)
        if existing_id is not None:
            claim_id = existing_id  # a restatement: nothing new to record
        else:
            claim_id = f"c:{new_id()}"
            claim_ids[key] = claim_id  # a same-beat repeat collapses too
            events.append(
                claim_recorded(
                    claim_id=claim_id,
                    statement=statement,
                    subject_refs=subject_refs,
                    truth=truth,
                    origin=origin,
                )
            )

        if origin == "dialogue" and pc.speaker and pc.speaker.strip():
            speaker_ref = resolve_actor(pc.speaker)
            # A restatement never overwrites a belief the speaker ALREADY holds (D-58): that row may
            # carry a propagated rumor's decayed confidence and its `learned_from` chain (P5).
            if speaker_ref is not None and not (
                existing_id is not None and await holds(speaker_ref, claim_id)
            ):
                believed.setdefault(speaker_ref, set()).add(claim_id)
                confidence = (
                    pc.confidence
                    if (pc.confidence is not None and 0.0 <= pc.confidence <= 1.0)
                    else _DEFAULT_BELIEF_CONFIDENCE
                )
                events.append(
                    belief_changed(actor_id=speaker_ref, claim_id=claim_id, confidence=confidence)
                )

    return events
