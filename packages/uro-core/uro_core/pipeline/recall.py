"""Structured recall (docs/04, 05).

Phase 1 recall is entity-triggered and deterministic: figure out which known actors
are on stage (their name/alias appears in the intent or recent narration), then pull
their beliefs and every claim about them or about a name-token mentioned in the beat.
The result is injected into the narrator prompt as established facts/rumors — which is
what lets a knowledgeable character contradict a lie the engine knows is false.

Semantic (embedding) recall is a later increment; this is the "what is *true* here?"
half that always beats semantic search when refs exist (docs/04).
"""

from __future__ import annotations

import logging
import re

from pydantic import BaseModel, Field

from uro_core.domain.events import BeatResolvedPayload, SceneTold
from uro_core.pipeline.pacing import pacing_line
from uro_core.pipeline.prompts import DEFAULT_ENV, PromptEnv
from uro_core.ports.projections import EngineStore
from uro_core.providers.base import PLAYER_ACTION, Message
from uro_core.timeline.models import (
    ActorView,
    BeliefView,
    ClaimView,
    FactionView,
    ParticipantNote,
    PlaceView,
    ThreadView,
)

logger = logging.getLogger(__name__)


class CharacterCard(BaseModel):
    """The acting player's character as the narrator is told of it (D-144)."""

    name: str
    role: str = ""
    lines: list[str] = Field(default_factory=list)  # the ruleset's own words for the sheet
    holds: list[str] = Field(default_factory=list)  # what the world says they hold, by name


class RecallBundle(BaseModel):
    recent_beats: list[BeatResolvedPayload]
    actors: list[ActorView]  # whoever the last turns or the intent name, there or not
    claims: list[ClaimView]  # relevant claims, truth-annotated
    beliefs: list[BeliefView]  # beliefs held by on-stage figures
    # claims an on-stage figure BELIEVES but that aren't otherwise on-stage (e.g. a tavern
    # keeper's rumor about an absent hero) — carried only to render the belief, not as scene facts.
    belief_claims: list[ClaimView] = Field(default_factory=list)
    memories: list[str] = Field(default_factory=list)  # semantic recall of older beats (docs/04)
    # LIVE plots (state active/offered) — campaign-wide context so the narrator can weave the
    # ongoing stakes, and so a Reaction-Layer thread-state change (D-33) actually reaches the
    # story instead of only mutating proj_threads invisibly. Not scene-scoped (threads have no
    # entity refs); dormant/resolved/dead are excluded (not in play / concluded).
    active_threads: list[ThreadView] = Field(default_factory=list)
    # PLACES the beat mentions (name-matched, like on-stage actors) — so the narrator sees a place's
    # current state (docs/04 gap B4: a place changing hands or being DESTROYED was invisible; the
    # meteor's crater, a holding that changed owner). Closes the last structured-recall deferral.
    places: list[PlaceView] = Field(default_factory=list)
    # FACTIONS the beat mentions (name-matched, like places) — shown to the extractor as KNOWN
    # FACTIONS so it reuses an existing faction's exact name instead of minting a variant (D-51).
    factions: list[FactionView] = Field(default_factory=list)
    # In-fiction days the clock moved outside play since the turns in `recent_beats` (D-84): a
    # skip, a game's pass_time, a time-skip fork. Set by the engine for the narrator only.
    days_since_last_scene: int = 0
    # Who the player's character is, and how they stand (D-144). Set by the engine.
    character: CharacterCard | None = None
    # Where the last turn that recorded it left this character's scene (D-145); None: nobody has
    # said, or it is over (days went by, a fight broke out).
    scene: SceneTold | None = None
    # How the game has these people look, by actor id, where it says (D-166). Set by the engine.
    looks: dict[str, str] = Field(default_factory=dict)
    # The story before `recent_beats`, a sentence a turn, oldest first (D-146).
    story: list[str] = Field(default_factory=list)
    # the search for older memories failed (D-143): what's here stands without them
    search_failed: bool = False
    # The acting player's out-of-world notes (B8) — knowledge that survives a fork (time-loop/NG+),
    # rendered as the player's private recollection ONLY; never canon, never an NPC belief.
    participant_notes: list[ParticipantNote] = Field(default_factory=list)
    # Claims recorded in the last few beats that aren't otherwise recalled — often ones with no
    # subject on stage ("the Watch says it's frightened talk"). For the EXTRACTOR only, so a
    # reworded repeat of something said a beat ago reads as known (live run, 2026-10-31: one fact
    # recorded three times); the narrator doesn't render them.
    recent_claims: list[ClaimView] = Field(default_factory=list)


# How much of the story before the window the narrator is told (D-146): how it opened, which says
# who the character is and why they came, and the turns that led here.
STORY_OPENING = 3
STORY_LATEST = 40

# how many of the latest claims the extractor sees as known (live run, 2026-10-31)
RECENT_CLAIMS = 15


def memory_embed_text(intent: str, narration: str) -> str:
    """The text a beat's memory is embedded as (D-75): the player's intent with the narration, so
    a later callback that echoes what the player DID finds the beat even when the narration never
    put it in words (measured: "afraid of deep water" was in the intent only). The narrator is
    shown the narration alone. An empty intent embeds the narration, as before D-75."""
    return f"Player: {intent.strip()}\n{narration}" if intent.strip() else narration


def _name_token(name: str) -> str:
    return f"name:{name.strip().lower()}"


def _mentions(haystack: str, term: str) -> bool:
    """Whole-word (phrase) match — avoids 'Ed' matching 'medal' or 'Al' matching 'also'."""
    term = term.strip().lower()
    if not term:
        return False
    return re.search(rf"\b{re.escape(term)}\b", haystack) is not None


def scene_of(recent: list[BeatResolvedPayload], pc_actor_id: str) -> SceneTold | None:
    """The latest recorded scene `pc_actor_id` is in (D-145). A scene leaves out who acted, so
    another player's counts only when it lists this character, and then they are there too. None
    for a character none of these turns had in it: someone new on a What if, or away from it."""
    for beat in reversed(recent):
        if beat.scene is None:
            continue
        if beat.pc_actor_id == pc_actor_id:
            return beat.scene
        if pc_actor_id and pc_actor_id in beat.scene.present:
            others = [i for i in beat.scene.present if i != pc_actor_id]
            with_them = [*others, beat.pc_actor_id] if beat.pc_actor_id else others
            return beat.scene.model_copy(update={"present": with_them})
    return None


async def assemble_recall(
    store: EngineStore,
    branch_id: str,
    intent_text: str,
    recency: int,
    *,
    participant_id: str = "",
    world_ref: str = "",
    pc_actor_id: str = "",
) -> RecallBundle:
    recent = await store.recent_beats(branch_id, recency)
    # Scan the intent plus the recent window's intent AND narration, so an actor active
    # in an ongoing exchange (referred to by pronoun this beat) stays on stage.
    haystack = " ".join(
        [intent_text, *(b.intent_text for b in recent), *(b.narration for b in recent)]
    ).lower()

    actors_all = await store.list_actors(branch_id)
    # who the scene has there is on stage even if nobody's words name them since (D-145)
    scene = scene_of(recent, pc_actor_id)
    there = set(scene.present) if scene is not None else set()
    on_stage = [
        a
        for a in actors_all
        if a.status != "dead"  # a dead actor is not a live present character (docs/02)
        and (
            a.actor_id in there
            or _mentions(haystack, a.name)
            or any(_mentions(haystack, al) for al in a.aliases)
        )
    ]
    on_stage_ids = {a.actor_id for a in on_stage}

    # Places/factions the beat MENTIONS (by name), like on-stage actors. Computed here (not just for
    # the narrator's place-state block below) so a claim ABOUT one surfaces too: a module rumor
    # carries pack refs like "f:red-band"/"p:vault" in subject_refs (never a name: token, since the
    # extractor only mints those for unresolved actors) — so without this, a rumor about an on-stage
    # faction/place was invisible even while its name was on stage (docs/04 B4).
    places = [p for p in await store.list_places(branch_id) if _mentions(haystack, p.name)]
    factions = [f for f in await store.list_factions(branch_id) if _mentions(haystack, f.name)]
    on_stage_entity_ids = (
        on_stage_ids | {p.place_id for p in places} | {f.faction_id for f in factions}
    )

    def relevant(claim: ClaimView) -> bool:
        for ref in claim.subject_refs:
            if ref in on_stage_entity_ids:
                return True
            if ref.startswith("name:") and _mentions(haystack, ref[len("name:") :]):
                return True
        return False

    all_claims = await store.list_claims(branch_id)
    # A claim retracted to false (superseded by a change, D-70, or an expired rumor, C5) is no
    # longer world state: it reached the narrator as an "unverified rumor" before.
    claims = [c for c in all_claims if relevant(c) and c.truth != "false"]

    beliefs: list[BeliefView] = []
    for actor in on_stage:
        beliefs.extend(await store.beliefs_of(branch_id, actor.actor_id))

    # A belief about an off-stage subject (a rumor an on-stage NPC holds) still needs its claim
    # to be rendered — fetch those, separately, so they surface as beliefs and not scene facts.
    known_ids = {c.claim_id for c in claims}
    wanted = {b.claim_id for b in beliefs} - known_ids
    # (a retracted claim stays out of the belief channel too — review: "Tobin is certain the Barque
    # is sealed" still reached the narrator after the seal was broken)
    belief_claims = [c for c in all_claims if c.claim_id in wanted and c.truth != "false"]

    # Live plots (campaign-wide): the stakes the narrator should keep in play. Ordered by id for
    # a deterministic prompt (list_threads is already branch-scoped + ordered).
    active_threads = [
        t for t in await store.list_threads(branch_id) if t.state in ("active", "offered")
    ]

    # (on-stage `places`/`factions` were computed above, before `relevant`, so a claim about one
    # surfaces; the narrator's place-state block below reuses `places`.)

    # The acting player's out-of-world notes (B8): pinned OR entity-triggered (surfaced this beat).
    # Best-effort like semantic recall — a failure here must not sink the beat. Fetched only for the
    # ACTING participant (party isolation), scoped to the world (survives a within-world fork).
    participant_notes: list[ParticipantNote] = []
    if participant_id and world_ref:
        all_notes: list[ParticipantNote] = []
        try:  # narrow: only the STORE call is best-effort — a filter bug below should surface
            all_notes = await store.participant_notes(participant_id, world_ref)
        except Exception:  # degrade to no notes, but LOG it (e.g. an unmigrated DB)
            logger.warning(
                "participant recall failed for %s in world %s", participant_id, world_ref
            )
        participant_notes = [
            n
            for n in all_notes
            # a ref may be prefixed ("name:vault") or bare ("vault") — match the bare term
            if n.pinned or any(_mentions(haystack, ref.split(":", 1)[-1]) for ref in n.entity_refs)
        ]

    # The latest claims, minus what's already recalled (over-fetched so those don't shrink the
    # window). A module rumor is left out in the query itself: it is never a restatement target
    # (D-58), so a narrator confirming one must still be free to record it — and a reaction pass
    # that spreads many rumors must not crowd the window out (review).
    recalled_ids = {c.claim_id for c in [*claims, *belief_claims]}
    latest = await store.recent_claims(
        branch_id, RECENT_CLAIMS + len(recalled_ids), exclude_origins=("module",)
    )
    recent_claims = [c for c in latest if c.claim_id not in recalled_ids][:RECENT_CLAIMS]

    return RecallBundle(
        recent_beats=recent,
        scene=scene,
        actors=on_stage,
        claims=claims,
        beliefs=beliefs,
        belief_claims=belief_claims,
        active_threads=active_threads,
        places=places,
        factions=factions,
        participant_notes=participant_notes,
        recent_claims=recent_claims,
    )


def _certainty(confidence: float) -> str:
    """Turn a belief's confidence into certainty phrasing — the rumor-distortion signal the
    narrator needs to hedge a garbled, third-hand belief (docs/02)."""
    if confidence >= 0.75:
        return "is certain"
    if confidence >= 0.45:
        return "believes"
    return "has heard a rumor"


# The recalled beats' header (D-78). Built in code, so it reaches a pack that overrides
# narrator.system.j2. The long run's narrator had the planted fact in hand for 12/12 callbacks and
# used it for 8: it dodged a nickname the player said aloud (the template's "never speak for the
# player") and gestured at details instead of naming them.
RECALL_HEADER = (
    "YOU RECALL (from earlier in the campaign). If the player's action refers back to one of "
    "these, bring back its specific name, object or words. Saying aloud words the player's intent "
    "says they speak (a name, an oath) is narrating their action, not speaking for them:"
)
# What recall brought back and the beat's DIRECTION sit in the final user message, beside the
# intent, which follows this marker (D-78): the anthropic, codex and CLI adapters join every system
# message into one block at the top, so only the last turn keeps its place next to the action.
# (`PLAYER_ACTION` is the marker; the intent always follows it, with or without blocks.)


def time_passed_line(days: int) -> str:
    span = "1 day has" if days == 1 else f"{days} days have"
    return (
        f"TIME PASSED: {span} gone by since the turns above. That scene is over; open on the "
        "present, unless the player's action returns to it."
    )


def _person(a: ActorView, looks: dict[str, str] | None = None) -> str:
    who = f"{a.name} ({a.role})" if a.role and a.role != "pc" else a.name
    said = (looks or {}).get(a.actor_id)
    return f"{who} [as the game has them: {said}]" if said else who


def _character_lines(card: CharacterCard) -> str:
    """The player's character for the narrator (D-144)."""
    who = f"{card.name} ({card.role})" if card.role and card.role != "pc" else card.name
    lines = [f"- {line}" for line in card.lines]
    if card.holds:
        lines.append("- Carries: " + ", ".join(card.holds))
    return "\n".join(
        [
            f'THE PLAYER\'S CHARACTER ("you"): {who}. For you to tell by, never to list: let it '
            "show in what comes easily, what is hard and what they have to hand. Never give its "
            "numbers.",
            *lines,
        ]
    )


def _bare(name: str) -> str:
    return re.sub(r"^(the|a|an)\s+", "", " ".join(name.lower().split()))


def scene_split(
    scene: SceneTold, people: list[ActorView]
) -> tuple[list[ActorView], list[ActorView]]:
    """`people` as (there with the character, only spoken of), by the recorded scene (D-145).
    Someone known only by words the scene has for a person there ("the guard") may be them or may
    not: in neither list."""
    here = [a for a in people if a.actor_id in scene.present]
    unnamed = {_bare(o) for o in scene.others}
    return here, [
        a for a in people if a.actor_id not in scene.present and _bare(a.name) not in unnamed
    ]


def _scene_lines(scene: SceneTold, people: list[ActorView], looks: dict[str, str]) -> str:
    here, elsewhere = scene_split(scene, people)
    there = ", ".join([*(_person(a, looks) for a in here), *scene.others]) or "nobody else"
    lines = ["THE SCENE AS THIS TURN BEGINS (the player's action may change it):"]
    if scene.place:
        lines.append(f"- Where: {scene.place}")
    lines.append(f"- Here with the player's character: {there}")
    if elsewhere:
        lines.append(
            "- Spoken of, NOT here (they can't speak or act unless the story brings them, or the "
            "player goes to them): " + ", ".join(_person(a, looks) for a in elsewhere)
        )
    return "\n".join(lines)


def build_narrator_messages(
    recall: RecallBundle,
    intent_text: str,
    *,
    pc_actor_id: str = "",
    mechanics_traces: list[str] | None = None,
    directives: str = "",
    style: str = "",
    env: PromptEnv | None = None,
    paced_thread: ThreadView | None = None,
) -> list[Message]:
    # each statement once: a rule that records the same rumor on every trigger (Ashfall's failed-
    # check talk) would otherwise list it once per copy (review)
    facts = list(dict.fromkeys(c.statement for c in recall.claims if c.truth == "true"))
    rumors = list(dict.fromkeys(c.statement for c in recall.claims if c.truth != "true"))
    # belief_claims render on-stage NPCs' beliefs (below) but are NOT scene facts/rumors.
    claim_by_id = {c.claim_id: c for c in [*recall.claims, *recall.belief_claims]}
    name_by_id = {a.actor_id: a.name for a in recall.actors}
    # Who present believes what — joined to already-recalled claims, no extra queries. Confidence
    # is surfaced as certainty phrasing so the narrator can tell an eyewitness from a garbled,
    # third-hand rumor (a low-confidence belief → "has heard a rumor", not settled knowledge).
    belief_lines = [
        f"- {name_by_id[b.actor_id]} {_certainty(b.confidence)}: "
        f"{claim_by_id[b.claim_id].statement}"
        for b in recall.beliefs
        if b.actor_id in name_by_id and b.claim_id in claim_by_id
    ]

    context_lines = []
    if recall.story:
        context_lines.append("THE STORY SO FAR:\n" + "\n".join(f"- {s}" for s in recall.story))
    if recall.character is not None:
        context_lines.append(_character_lines(recall.character))
    # In a party (OQ-7), multiple PCs are on stage — tell the narrator WHOSE action the intent is,
    # so it doesn't attribute the swing to the wrong PC (cross-phase review P7xP1). Solo: harmless.
    acting_name = recall.character.name if recall.character else name_by_id.get(pc_actor_id)
    if acting_name:
        context_lines.append(
            f"ACTING CHARACTER: the player's intent below is {acting_name}'s action — "
            f"narrate it as {acting_name}."
        )
    beside_intent = []  # D-78: the final user message, before the intent
    # The turns above end where the last scene ended; if the clock moved since outside play, say
    # so (D-84) — in two long runs no beat after a skip acknowledged the days, and 4 of 6 resumed
    # the pre-skip moment. Only an integer comes from state.
    if recall.days_since_last_scene > 0 and recall.recent_beats:
        beside_intent.append(time_passed_line(recall.days_since_last_scene))
    if recall.memories:
        beside_intent.append(RECALL_HEADER + "\n" + "\n".join(f"- {m}" for m in recall.memories))
    # The player's out-of-world notes (B8): the player's PRIVATE edge across loops/lives. Addressed
    # to the player, explicitly walled off from canon — the narrator may let it inform the player's
    # choices but must NOT state it as public fact or put it in an NPC's mouth.
    if recall.participant_notes:
        context_lines.append(
            "WHAT YOU (THE PLAYER) REMEMBER FROM A PREVIOUS LIFE/LOOP "
            "(known ONLY to you — the world and its people do NOT know this; it is your private "
            "edge, never state it as public fact or through another character):\n"
            + "\n".join(f"- {n.text}" for n in recall.participant_notes)
        )
    if facts:
        context_lines.append("ESTABLISHED FACTS (true):\n" + "\n".join(f"- {f}" for f in facts))
    if rumors:
        context_lines.append("RUMORS (unverified):\n" + "\n".join(f"- {r}" for r in rumors))
    if belief_lines:
        context_lines.append(
            "PRESENT CHARACTERS' BELIEFS (may be false):\n" + "\n".join(belief_lines)
        )
    people = [a for a in recall.actors if a.actor_id != pc_actor_id or recall.character is None]
    if recall.scene is not None:
        context_lines.append(_scene_lines(recall.scene, people, recall.looks))
    elif people:  # nobody has said who is there: a name in the last turns is all there is to go on
        context_lines.append(
            "NAMED LATELY (the turns above say who is there and who is only spoken of): "
            + ", ".join(_person(a, recall.looks) for a in people)
        )
    # Ongoing plots (docs/17): the live stakes the narrator should keep in motion — this is how a
    # Reaction-Layer thread-state change (a dormant plot the engine just woke) reaches the story.
    if recall.active_threads:
        context_lines.append(
            "ACTIVE THREADS (ongoing plots — keep them in motion):\n"
            + "\n".join(f"- {t.stakes}" for t in recall.active_threads)
        )
    # Places in the scene + their CURRENT state (docs/04 B4): so the narrator honors a place that
    # was destroyed or changed — never describe a crater as the town it used to be.
    if recall.places:
        place_lines = []
        for p in recall.places:
            state = "" if p.status == "active" else f" [{p.status.upper()}]"
            desc = f" — {p.description}" if p.description else ""
            place_lines.append(f"- {p.name}{state}{desc}")
        context_lines.append("PLACES (current state — honor it):\n" + "\n".join(place_lines))
    # Mechanics results the ruleset produced this beat (docs/06): the narrator MUST honor the
    # outcome — a failed persuade check cannot be narrated as a success.
    if mechanics_traces:
        context_lines.append(
            "MECHANICS (weave these outcomes in — do not contradict them; each line names who "
            "acted, so tell it as that character's act and no one else's; a success gets what was "
            "tried and a failure does not; the numbers are the "
            'rules\' working, so never give a number, a roll or "points" in the prose — show a '
            "blow by what it does):\n" + "\n".join(f"- {t}" for t in mechanics_traces)
        )
    if directives:
        beside_intent.append(f"DIRECTION: {directives}")
    # A quiet plot the pacing director names (D-95; only when the world opts in, D-96), last, next
    # to the action: in the live A/B the narrator brought it back 44/80 against 0/80, overriding the
    # player 0/80. The wording is the world's `pacing.j2`.
    if paced_thread is not None:
        beside_intent.append(pacing_line(paced_thread.stakes, env))

    system = (env or DEFAULT_ENV).render("narrator.system.j2", style=style)
    messages = [Message(role="system", content=system)]
    if context_lines:
        messages.append(Message(role="system", content="\n\n".join(context_lines)))
    for beat in recall.recent_beats:
        if not beat.intent_text or not beat.narration:
            continue
        messages.append(Message(role="user", content=beat.intent_text))
        messages.append(Message(role="assistant", content=beat.narration))
    # The marker always precedes the intent, so engine text only ever comes BEFORE the first one:
    # a player who types a recall block or a DIRECTION line types it after the marker, as part of
    # their action (review: with a bare intent the two were byte-identical).
    final = "\n\n".join([*beside_intent, PLAYER_ACTION + intent_text])
    messages.append(Message(role="user", content=final))
    return messages
