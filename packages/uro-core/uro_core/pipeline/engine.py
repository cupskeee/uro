"""Beat pipeline (docs/05, 10, 13).

context → [plan → mechanics] → narrate → extract → gauntlet → commit. Phase 1's epistemic
loop (recall → narrate → extract) stands; Phase 3 (D-28) inserts the planner + mechanics gate
when a ruleset is bound: the planner classifies intent and picks affordances, plan validation
fences it (D-21), and the ruleset resolves the checks deterministically. With no ruleset
bound (Phase 0/1 compat, `--bare`) the planner/gate are skipped and the flow is unchanged.
"""

from __future__ import annotations

import asyncio
import copy
import hashlib
import logging
from collections.abc import AsyncIterator, Awaitable, Callable
from typing import Any, NamedTuple, cast, get_args

from pydantic import BaseModel, Field

from uro_core.domain.events import (
    CausedBy,
    DomainEvent,
    NoticedCue,
    SceneTold,
    ThreadState,
    WorldTime,
    actor_created,
    actor_threat_noted,
    beat_resolved,
    check_resolved,
    claim_recorded,
    encounter_ended,
    item_transferred,
    mode_changed,
    ruleset_cause,
    sheet_updated,
    thread_state_changed,
    time_advanced,
)
from uro_core.domain.ids import new_id
from uro_core.engines.rules import FiredAction, evaluate_agendas, evaluate_rules
from uro_core.engines.rules_gauntlet import GauntletResult, run_rules_gauntlet
from uro_core.errors import (
    EmptyNarrationError,
    PlannerError,
    ProviderError,
    StaleStateError,
    UnboundParticipantError,
)
from uro_core.pipeline.encounter import (
    ChoiceRefused,
    TurnChoice,
    fighters_of,
    join_fight,
    open_fight,
    replay_fight,
    run_encounter,
    still_held,
    take_turn,
)
from uro_core.pipeline.extraction import (
    FOE_PROVENANCE,
    Extraction,
    build_extractor_messages,
    canonical_name,
    is_placeholder,
    noticed_cues,
    offered_suggestions,
    parse_extraction,
    run_gauntlet,
    scene_told,
    synopsis_of,
    touched_threads,
)
from uro_core.pipeline.mechanics import (
    MechanicsResult,
    ResolvedCheck,
    check_modifiers,
    encounter_trigger,
    resolve_mechanics,
)
from uro_core.pipeline.pacing import (
    PacingReport,
    PacingSettings,
    pacing_report,
    quiet_thread,
    world_settings,
)
from uro_core.pipeline.plan import (
    MAX_FOES,
    AskedPlan,
    BeatPlan,
    PlanFoe,
    PlanMechanic,
    build_planner_messages,
    parse_plan,
    same_kind,
    validate_plan,
)
from uro_core.pipeline.prompts import DEFAULT_ENV, PromptEnv
from uro_core.pipeline.recall import (
    STORY_LATEST,
    STORY_OPENING,
    CharacterCard,
    RecallBundle,
    assemble_recall,
    build_narrator_messages,
    memory_embed_text,
    scene_split,
)
from uro_core.ports.projections import EngineStore
from uro_core.providers.base import Message
from uro_core.providers.router import ProviderRouter
from uro_core.rulesets.base import (
    ActionSpec,
    CharSpec,
    CharSpecError,
    Choice,
    Combatant,
    EncounterCtx,
    EncounterOutcome,
    Holding,
    Ruleset,
    ThreatScale,
    after_cues,
    award_for,
    build_character,
    cues_of,
    fight_view,
    join_threat,
    leaving_sheet,
    looks_of,
    pending_choices,
    read_threat,
    ruleset_contract_problem,
    sheet_lines,
    standing,
    threat_scale,
    turn_acts,
)
from uro_core.rulesets.rng import Rng
from uro_core.timeline.beats import fight_checks
from uro_core.timeline.clock import day_cue
from uro_core.timeline.models import ActorView, Campaign, Commit, ThreadView
from uro_core.worldpack.rules import RulePack

logger = logging.getLogger(__name__)

# The shapes the planner and extractor must return, for a provider that can enforce a schema
# (Anthropic structured outputs). `parse_plan`/`parse_extraction` still validate every reply.
_PLAN_SCHEMA = AskedPlan.model_json_schema()
_EXTRACTION_SCHEMA = Extraction.model_json_schema()
_FOE_CHARS = 80  # of the words naming a foe the story showed (D-127)
_EXCERPT = 500  # chars of an unusable LLM response kept in the warning log, for diagnosis
_STALE_TRIES = 5  # times a rules pass is worked out again when another writer gets in first
_MAX_CASCADE_HOPS = 3  # C6 (D-54): extra reaction hops a counter change may set off, per pass


def _log_drops(label: str, result: GauntletResult) -> None:
    """The dropped-action audit (B11, D-40): a rule did nothing — say which, and why."""
    if result.drops:
        logger.warning(
            "%s dropped %d action(s): %s",
            label,
            len(result.drops),
            "; ".join(f"{d.rule_id}/{d.do}→{d.ref}: {d.reason}" for d in result.drops),
        )


class BeatResult(BaseModel):
    beat_id: str
    narration: str
    commit_id: str
    extracted: int = 0  # number of state events canonicalized from the prose
    checks: int = 0  # ruleset checks resolved this beat (planner→mechanics gate)
    check_traces: list[str] = Field(
        default_factory=list
    )  # per-check trace, not just the count (B9)
    suggestions: list[str] = Field(default_factory=list)  # affordance-grounded hints (D-23)
    # D-98: what a client can show a player beside the narration. The beat's mode ("encounter"
    # when a fight resolved in it, else "freeroam"); the branch's in-fiction day once the beat and
    # any day it passed are committed; and the entities the beat itself made — people, places,
    # factions, plots — by id and name, scene-safe like the `state` sections (no claims: their
    # truth is operator-only, D-45).
    mode: str = "freeroam"
    world_day: int = 0
    created: list[CreatedEntity] = Field(default_factory=list)
    # each free-roam check's ruleset-graded outcome, without its trace: a trace is the ruleset's
    # own text and may carry sheet values (an opponent's AC), which a player isn't shown (D-46)
    outcomes: list[CheckOutcome] = Field(default_factory=list)
    # D-103: the plots whose state the beat changed — through its narration (D-52), the world's
    # rules reacting to it, or the days it passed — and the ones its rules created
    threads_changed: list[ThreadChange] = Field(default_factory=list)
    # D-112: the fight this beat left waiting on a player's choice (a campaign playing fights turn
    # by turn), or None
    encounter: EncounterWait | None = None
    # D-113: the choices the ruleset leaves on the acting player's character after this beat (a
    # level-up to spend, a setback to pick); they wait, play doesn't
    choices: list[Choice] = Field(default_factory=list)
    # D-122: the ruleset's cues the beat's narration showed happening to the acting character.
    # A report: the engine changed nothing because of one.
    cues: list[NoticedCue] = Field(default_factory=list)
    # D-143: what this turn went without because a model call failed: `extraction` (what the story
    # established was not recorded), `recall` (older memories weren't searched). [] normally.
    degraded: list[str] = Field(default_factory=list)


class EncounterWait(BaseModel):
    """A fight waiting on a player character's choice (D-112): whose turn it is and what they may
    do (the ruleset's `legal_actions`). The next beat for that character must carry an action."""

    encounter_id: str
    actor_id: str
    legal_actions: list[ActionSpec] = Field(default_factory=list)
    # D-114: the participant who plays that character, so a table with several characters in
    # one fight knows whose move it is (None when nobody is seated on it)
    participant_id: str | None = None
    # D-135: the acts that character has in this turn, when the ruleset says ({left, of})
    acts: dict[str, int] | None = None
    # D-136: what the fight looks like now (who stands where), in the ruleset's own terms, unread
    # by the engine and safe for every seat
    view: dict[str, Any] | None = None


class ThreadChange(BaseModel):
    thread_id: str
    stakes: str
    from_state: str  # "" for a plot the beat's reactions created
    to_state: str


class CheckOutcome(BaseModel):
    actor_id: str
    affordance: str
    outcome: str  # the ruleset's grade ("success", "partial", "miss", …), opaque to the engine
    # D-112: what the ruleset says a player may see of the roll (the actor's own dice, modifier,
    # band). Only for the ACTING player's own character: an NPC's numbers are hidden values.
    player_view: dict[str, Any] | None = None


class BeatMechanics(BaseModel):
    """What the rules decided, before the narration (D-100): the checks resolve and a fight
    resolves before the narrator speaks, so a client can show the roll first."""

    mode: str = "freeroam"  # "encounter" when a fight resolved in this beat
    outcomes: list[CheckOutcome] = Field(default_factory=list)


class CreatedEntity(BaseModel):
    kind: str  # "actor" | "place" | "faction" | "thread"
    id: str
    name: str  # a thread's stakes


_CREATED_KINDS = {
    "ActorCreated": ("actor", "actor_id", "name"),
    "PlaceCreated": ("place", "place_id", "name"),
    "FactionCreated": ("faction", "faction_id", "name"),
    "ThreadCreated": ("thread", "thread_id", "stakes"),
}


def _outcomes(ctx: _Context) -> list[CheckOutcome]:
    return [
        *(
            CheckOutcome(
                actor_id=c.actor_id,
                affordance=c.affordance,
                outcome=c.result.outcome,
                player_view=c.result.player_view if c.actor_id == ctx.pc_actor_id else None,
            )
            for c in ctx.checks
        ),
        *ctx.fight_outcomes,
    ]


def _fight_outcomes(events: list[DomainEvent], pc_actor_id: str) -> list[CheckOutcome]:
    """The acting player's own turn in a fight, as a check a client can show (D-118): the action,
    the ruleset's result for it and the part of the roll it lets that player see (on the turn, or
    among another turn's `views` when the ruleset resolves a round at once, D-119). A turn with
    no view still reports its action and result."""
    turns = [e.payload for e in events if e.event_type == "EncounterTurnTaken"]
    seen = {c.affordance: c for c in fight_checks(turns) if c.actor_id == pc_actor_id}
    return [
        CheckOutcome(
            actor_id=pc_actor_id,
            affordance=p["action"],
            outcome=seen[p["action"]].outcome if p["action"] in seen else p.get("result") or "",
            player_view=seen[p["action"]].player_view if p["action"] in seen else None,
        )
        for p in turns
        if p.get("chosen") is not None and p["actor_id"] == pc_actor_id
    ]


def outcome_line(
    winner_team: str | None, combatants: list[Combatant], names: dict[str, str]
) -> str:
    """How a decided fight ended, by name: a side's label ("aggressor") tells the narrator
    nothing about who won."""
    if winner_team is None:
        return "outcome: both sides fall"
    won = [names.get(c.actor_id, c.actor_id) for c in combatants if c.team == winner_team]
    return f"outcome: {', '.join(won) or winner_team} prevail{'s' if len(won) == 1 else ''}"


def by_name(text: str, names: dict[str, str]) -> str:
    """A ruleset's words with each actor id read as their name."""
    for actor_id in sorted(names, key=len, reverse=True):
        text = text.replace(actor_id, names[actor_id])
    return text


def fight_lines(events: list[DomainEvent], names: dict[str, str]) -> list[str]:
    """A fight's turns as the narrator is told them (D-118): who acted, on whom, the ruleset's
    own trace with ids read as names, and who that left out of the fight. A bare trace ("attack
    14 vs AC 11 → hit for 4") doesn't say whose blow it was, and live the narrator gave a foe's
    blows to the player's character and never said a character had fallen."""

    lines = []
    for p in (e.payload for e in events if e.event_type == "EncounterTurnTaken"):
        if not p.get("trace"):
            continue
        who = names.get(p["actor_id"], p["actor_id"])
        target = p.get("target_id") or ""
        aim = f" at {names.get(target, target)}" if target else ""
        line = f"{who} ({p['action']}{aim}): {by_name(p['trace'], names)}"
        fallen = [names.get(a, a) for a in p.get("out") or []]
        if fallen:
            line += f". Now out of the fight: {', '.join(fallen)}"
        lines.append(line)
    return lines


def _cues(events: list[DomainEvent]) -> list[NoticedCue]:
    """The cues the beat's own BeatResolved recorded (D-122)."""
    for e in events:
        if e.event_type == "BeatResolved":
            return [NoticedCue.model_validate(c) for c in e.payload.get("cues") or []]
    return []


def _created(events: list[DomainEvent]) -> list[CreatedEntity]:
    out = []
    for e in events:
        spec = _CREATED_KINDS.get(e.event_type)
        if spec is not None:
            kind, id_key, name_key = spec
            out.append(CreatedEntity(kind=kind, id=e.payload[id_key], name=e.payload[name_key]))
    return out


class _Context(BaseModel):
    """What context assembly produced for the narrator + commit (docs/13 BeatState subset)."""

    recall: RecallBundle
    plan: BeatPlan | None = None
    # actor_id → name of a foe this beat made (D-127): not in the store until the beat commits
    made_names: dict[str, str] = Field(default_factory=dict)
    mechanics_traces: list[str] = Field(default_factory=list)
    # actor_id → sheet after this beat's free-roam checks, for each actor a check changed (D-61):
    # committed with the beat, and the starting sheet of any encounter in the same beat
    check_sheets: dict[str, dict[str, Any]] = Field(default_factory=dict)
    # this beat's resolved checks, committed as CheckResolved so reaction rules can answer (D-64)
    checks: list[ResolvedCheck] = Field(default_factory=list)
    # the acting player's own turn in a fight, shown beside the checks (D-118)
    fight_outcomes: list[CheckOutcome] = Field(default_factory=list)
    # actor_id → the sheet this beat's dice were rolled on, as the store had it (None: none yet).
    # A sheet is committed whole, so the beat commits only if these still stand (D-139).
    sheets_read: dict[str, dict[str, Any] | None] = Field(default_factory=dict)
    degraded: list[str] = Field(default_factory=list)  # what a failed model call cost it (D-143)
    preview: bool = False  # a dry-run: it rolls dice of its own (D-140)
    directives: str = ""
    suggestions: list[str] = Field(default_factory=list)
    # The PC the ACTING participant drives this beat (OQ-7) — resolved once from participant_id and
    # reused by planning, the mechanics gate, and the encounter aggressor. "" = no bound PC.
    pc_actor_id: str = ""
    # The whole days the intent passes and the sentence that passes them (D-77), and the branch's
    # day when the beat began — read only when the intent passes a day (the advance's
    # compare-and-set base, so a skip or another advance during the beat isn't stacked on).
    cue_days: int = 0
    cue_evidence: str = ""
    world_day: int = 0
    rest_days: int = 0  # of those, the ones a check of the player's spent resting (D-155)
    # The quiet thread the pacing director names to the narrator on this beat (D-95), if any.
    paced_thread: ThreadView | None = None
    # D-112, a fight played turn by turn: the open fight (its start and turns) and the player's
    # choice this beat plays; whether this beat opened and/or closed a fight (so its commit is
    # wrapped in ModeChanged accordingly); and what the fight now waits on.
    fight: tuple[dict[str, Any], list[dict[str, Any]]] | None = None
    choice: TurnChoice | None = None
    fight_opens: bool = True
    fight_ends: bool = True
    waiting: EncounterWait | None = None
    sides: str = ""  # who stands against whom in a fight this beat began (D-152)


class _MadeFoe(NamedTuple):
    """A foe an attack makes (D-127): in the store only once its beat commits."""

    actor_id: str
    name: str
    threat: str
    many: int = 1  # more than one only under a ruleset whose sheets stand for groups (D-152)


# how a plan says the acting character without their id
_MYSELF = {"self", "me", "myself", "i", "you", "yourself", "the player", "player", "pc"}
_MAX_SIDE = 20  # creatures one attack can bring in against the one attacking (D-152)


class _Told(BaseModel):
    """What reading the narration found (the extractor's answer, past the gauntlet)."""

    events: list[DomainEvent] = Field(default_factory=list)
    threads: list[str] = Field(default_factory=list)  # live plots it brought into play (D-95)
    cues: list[NoticedCue] = Field(default_factory=list)
    suggestions: list[str] = Field(default_factory=list)
    synopsis: str = ""
    scene: SceneTold | None = None


# Said on every turn of a fight (D-161): live, the player's words put a friend beside them who
# wasn't in the scene, so not in the fight, and the narrator told her felling a man.
_ONLY_THEY = (
    "Nobody else fights. If the player's words put someone else in it, they take no part and "
    "strike nobody: tell it without their help, and say briefly that they aren't here, or hang "
    "back, whichever the story so far bears out."
)


def _opening_words(ctx: _Context) -> str:
    """What the narrator is told of a fight this beat began or joined. One the player now has a
    move in has not had that move (D-152): live, the narrator read the player's own words and told
    the opening blow as landed before a die was thrown."""
    begun = (
        "The player's character joins a fight under way."
        if ctx.fight is not None
        else (f"A fight breaks out: {ctx.sides}." if ctx.sides else "A fight breaks out.")
    )
    if ctx.sides:
        begun = f"{begun} {_ONLY_THEY}"
    if ctx.fight_ends:
        return f"{begun} Narrate it, honoring these outcomes."
    # a spell on themself, a potion, a rest before the blow: paid for, and so told (D-160)
    done = (
        "What MECHANICS says of the player's character before the fight HAS happened. But they "
        "have NOT struck or hit anyone yet: the attack the player means"
        if ctx.checks
        else "The player's character has NOT struck, cast or hit anything yet: what the player "
        "means"
    )
    return (
        f"{begun} {done} to do is their first move, still to be made, and nothing of it has landed "
        "or missed. Narrate how it starts, honoring any outcomes given, and stop where the player "
        "must choose that move."
    )


def _fighters(ctx: _Context, events: list[DomainEvent]) -> frozenset[str]:
    """Who has been in the fight a beat is part of: one already open, or one these events began."""
    ids = {c.actor_id for c in fighters_of(*ctx.fight)} if ctx.fight is not None else set()
    for e in events:
        if e.event_type == "EncounterStarted":
            ids |= set(e.payload.get("participants", []))
    return frozenset(ids)


def _sheets_relied_on(ctx: _Context, events: list[DomainEvent]) -> dict[str, dict[str, Any] | None]:
    """The sheets a beat read and now writes over, or takes into a fight that will (D-139)."""
    kept = {str(e.payload["actor_id"]) for e in events if e.event_type == "SheetUpdated"}
    for e in events:
        if e.event_type == "EncounterStarted":
            kept |= {str(c["actor_id"]) for c in e.payload.get("combatants", [])}
    return {a: sheet for a, sheet in ctx.sheets_read.items() if a in kept}


class _Shared:
    """What an Engine shares with its `with_ruleset` siblings: one router (a reload reaches every
    sibling), the per-branch style cache, and the per-branch react locks."""

    def __init__(self, router: ProviderRouter) -> None:
        self.router = router
        # Per-branch prompt style (tone) + template env, from the world's pack (docs/09). Cached.
        self.style_cache: dict[str, tuple[str, PromptEnv]] = {}
        # Per-branch `[clock]` settings (D-80), from WorldGenesis — immutable, so cached.
        self.clock_cache: dict[str, dict[str, Any]] = {}
        # Per-branch `[pacing]` settings (D-95), from WorldGenesis — immutable, so cached.
        self.pacing_cache: dict[str, PacingSettings] = {}
        # Per-branch lock serializing the Reaction pass IN-PROCESS (computation-tier review, D-34):
        # adjust_counter is a non-atomic read-modify-write (read via get_counter, later append the
        # baked absolute), so two react() passes that interleave on one branch lose an increment.
        # Round-robin serializes distinct-participant WS beats but NOT the un-arbitered Chronicler
        # POST path nor one participant on two connections — this lock covers both within a
        # process, and is SHARED by sibling engines so a second ruleset can't open a second lock
        # on the same branch. Another PROCESS's writes are caught at the commit instead
        # (`expected_head`, D-139).
        self.react_locks: dict[str, asyncio.Lock] = {}


# Yielded by `run_beat_stream(mark_narrated=True)` between the narration and the commit (D-71). No
# provider emits a NUL, so it can't collide with narration text.
NARRATION_DONE = "\x00narration-done"


async def rules_first(
    beat: Callable[[Callable[[BeatMechanics], None]], AsyncIterator[str]],
) -> AsyncIterator[str | BeatMechanics]:
    """A streamed beat with its `BeatMechanics` among the chunks, handed on the moment the rules
    have decided (D-148): not when the narrator's first words arrive, which is seconds later.

    `beat` opens the stream, given what to pass as `on_mechanics`. A caller that stops before the
    first words stops the beat, as if it had read the stream itself: nothing is committed."""
    told: asyncio.Queue[BeatMechanics] = asyncio.Queue()
    stream = beat(told.put_nowait)

    async def first_words() -> str | None:
        return await anext(stream, None)

    words = asyncio.create_task(first_words())
    rules = asyncio.create_task(told.get())
    try:
        await asyncio.wait({words, rules}, return_when=asyncio.FIRST_COMPLETED)
        if rules.done():
            yield rules.result()
        elif not told.empty():  # both in one step of the loop: the rules still go first
            yield await rules
        chunk = await words
    finally:
        rules.cancel()
        words.cancel()
        await asyncio.gather(rules, words, return_exceptions=True)
    if chunk is None:
        return
    yield chunk
    async for chunk in stream:
        yield chunk


class Engine:
    """Embeddable engine entry point. Wired with concrete adapters by the CLI/server."""

    def __init__(
        self,
        store: EngineStore,
        router: ProviderRouter,
        *,
        ruleset: Ruleset | None = None,
        recency: int = 8,
        semantic_k: int = 4,
        bare: bool = False,
        pacing: PacingSettings | None = None,
        threat: ThreatScale | None = None,
    ) -> None:
        # `threat`: the scale the extractor uses when NO ruleset is bound (D-116): a campaign
        # played without mechanics still has a game, and its people are still sized up in that
        # game's words. With a ruleset bound, the ruleset's own scale is used.
        self._threat = threat
        problem = ruleset_contract_problem(ruleset) if ruleset is not None else None
        if problem is not None:  # fail here, not mid-fight on a missing hook (D-65 review)
            raise ValueError(f"ruleset {getattr(ruleset, 'id', '?')!r} can't be used: {problem}")
        self._store = store
        # this engine's calls are metered into ITS store, passed on every call (D-66): a router
        # shared with another engine never meters this one's calls elsewhere (review)
        self._recorder = getattr(store, "record_llm_call", None)  # a bare test double: none
        self._shared = _Shared(router)
        # The bound ruleset enables the planner + mechanics gate (D-28). None → Phase-1 flow.
        self._ruleset = ruleset
        self._recency = recency
        self._semantic_k = semantic_k
        # bare = ablation baseline (thesis T1): a raw-transcript GM — no structured/
        # semantic recall, no extraction, no memory. Just the narrator over recent beats.
        self._bare = bare
        # The pacing director's settings for every branch, over each world's `[pacing]` (D-95): an
        # embedder's or an experiment's choice. None → each world's own.
        self._pacing = pacing

    def with_ruleset(self, ruleset: Ruleset | None) -> Engine:
        """A sibling engine bound to another ruleset (a server hosting campaigns of several
        rulesets). Same store and settings, and the SAME shared state: router, style cache, and
        react locks — so a reload reaches it, and a branch's react pass stays serialized whichever
        ruleset's engine runs it."""
        sibling = Engine(
            self._store,
            self._shared.router,
            ruleset=ruleset,
            recency=self._recency,
            semantic_k=self._semantic_k,
            bare=self._bare,
            pacing=self._pacing,
            threat=self._threat,
        )
        sibling._shared = self._shared
        return sibling

    @property
    def _router(self) -> ProviderRouter:
        return self._shared.router

    @property
    def _style_cache(self) -> dict[str, tuple[str, PromptEnv]]:
        return self._shared.style_cache

    async def _clock_from_intent(self, branch_id: str) -> bool:
        """Whether the world lets an intent's day cue move its clock (`[clock] from_intent`, D-80;
        on unless the pack turns it off)."""
        cache = self._shared.clock_cache
        if branch_id not in cache:
            cache[branch_id] = await self._store.world_clock(branch_id)
        return bool(cache[branch_id].get("from_intent", True))

    async def _paced_thread(self, branch_id: str, threads: list[ThreadView]) -> ThreadView | None:
        """The quiet thread to name to the narrator on this beat (D-95), from the branch's last
        beats; None when pacing is off, nothing has gone quiet, or one was named recently.
        Best-effort, like semantic recall: a failed read names nothing."""
        try:
            settings = self._pacing
            if settings is None:
                cache = self._shared.pacing_cache
                if branch_id not in cache:  # WorldGenesis is immutable, so cached
                    cache[branch_id] = await world_settings(self._store, branch_id)
                settings = cache[branch_id]
            if settings.quiet_after <= 0 or not threads:
                return None
            recent = await self._store.recent_beats(branch_id, settings.window)
            return quiet_thread(threads, recent, settings)
        except Exception as exc:
            logger.warning("pacing: couldn't choose a quiet thread: %s", exc)
            return None

    async def pacing(self, branch_id: str) -> PacingReport:
        """What the pacing director sees on a branch (D-95): each live thread's quiet beats and
        the thread the next beat would name."""
        return await pacing_report(self._store, branch_id, settings=self._pacing)

    @property
    def _react_locks(self) -> dict[str, asyncio.Lock]:
        return self._shared.react_locks

    def rebind_router(self, router: ProviderRouter) -> None:
        """Swap the provider router in place (D-47 slice 4: reload-without-restart). The engine is
        otherwise long-lived; this lets a registry change take effect without bouncing the process.

        NOTE (holistic-review MEDIUM, named deferral): a beat reads `self._router` at SEVERAL points
        (narrator/planner/extractor/embedder), so a reload landing mid-beat can make that beat
        use a MIX of the old and new routers. Both are complete, valid routers (an incomplete one is
        refused at build time — see `build_router_from_registry`), so the worst case is a single
        mixed-provider beat, never a crash or a leak. A true per-beat router snapshot (thread one
        router through the pipeline helpers) is the clean fix — deferred, low-impact. Siblings
        from `with_ruleset` share the router, so this rebinds them too."""
        self._shared.router = router

    @property
    def router(self) -> ProviderRouter:
        """The current provider router — read it at call time, since `rebind_router` replaces it."""
        return self._router

    @property
    def ruleset_id(self) -> str:
        """The id of the bound ruleset ('' if none). The server compares it with a campaign's pin
        to pick the engine for that ruleset (`with_ruleset`), so a campaign never plays under
        another ruleset's sheets (D-30 per-campaign binding)."""
        return self._ruleset.id if self._ruleset is not None else ""

    async def _prompt_style(self, branch_id: str) -> tuple[str, PromptEnv]:
        """The world's narrator style + prompt-pack env for a branch (cached). A world created
        without a pack yields ('', DEFAULT_ENV) — the shipped default templates, no tone."""
        if branch_id not in self._style_cache:
            style, overrides = await self._store.world_style(branch_id)
            env = PromptEnv(overrides) if overrides else DEFAULT_ENV
            self._style_cache[branch_id] = (style, env)
        return self._style_cache[branch_id]

    async def _recall(
        self,
        branch_id: str,
        intent_text: str,
        participant_id: str = "",
        world_ref: str = "",
        pc_actor_id: str = "",
    ) -> RecallBundle:
        """Structured recall + semantic recall of older beats (docs/04) + the acting player's
        out-of-world notes (B8).

        Structured recall always stands; semantic recall is best-effort aux — an embed
        or vector-search failure (provider down, a mismatched embedder dimension on the
        branch) degrades to structured-only, never crashes the beat.
        """
        if self._bare:  # ablation: transcript only, no state
            recent = await self._store.recent_beats(branch_id, self._recency)
            return RecallBundle(recent_beats=recent, actors=[], claims=[], beliefs=[])
        recall = await assemble_recall(
            self._store,
            branch_id,
            intent_text,
            self._recency,
            participant_id=participant_id,
            world_ref=world_ref,
            pc_actor_id=pc_actor_id,
        )
        try:  # days the clock moved outside play since the last scene (D-84), for the narrator
            recall.days_since_last_scene = await self._store.days_since_last_beat(branch_id)
        except Exception as exc:  # best-effort, like semantic recall
            logger.warning("couldn't read the days since the last scene: %s", exc)
        if recall.days_since_last_scene > 0:
            recall.scene = None  # that scene is over (`time_passed_line`): nobody is still in it
        try:  # the story before the window, a sentence a turn (D-146)
            recall.story = await self._story_so_far(branch_id, pc_actor_id)
        except Exception as exc:
            logger.warning("couldn't read the story so far: %s", exc)
        return recall

    async def _story_so_far(self, branch_id: str, pc_actor_id: str) -> list[str]:
        beats = await self._store.synopses(
            branch_id, skip=self._recency, first=STORY_OPENING, last=STORY_LATEST
        )
        if not {b.pc_actor_id for b in beats if b.pc_actor_id} - {pc_actor_id}:
            return [b.synopsis for b in beats]
        # "You" is whoever's turn it was: another player at the table, or who played this story
        # before a What if gave it to someone new.
        names = {a.actor_id: a.name for a in await self._store.list_actors(branch_id)}
        return [
            f'({names[b.pc_actor_id]}\'s turn: "you" is {names[b.pc_actor_id]}) {b.synopsis}'
            if b.pc_actor_id in names
            else b.synopsis
            for b in beats
        ]

    async def _character_card(self, branch_id: str, pc_actor_id: str) -> CharacterCard | None:
        """The acting character for the narrator (D-144). Best-effort: told without it."""
        if self._bare or not pc_actor_id:
            return None
        try:
            actor = await self._store.get_actor(branch_id, pc_actor_id)
            if actor is None:
                return None
            sheet = await self._store.get_sheet(branch_id, pc_actor_id)
            held = await self._store.holdings(branch_id, pc_actor_id)
            return CharacterCard(
                name=actor.name,
                role=actor.role,
                lines=sheet_lines(self._ruleset, sheet),
                holds=[str(h["name"]) for h in held],
            )
        except Exception as exc:
            logger.warning("couldn't read the character for the narrator: %s", exc)
            return None

    async def _looks(
        self, branch_id: str, people: list[ActorView], pc_actor_id: str
    ) -> dict[str, str]:
        """How the game has these people look (D-166), so the story shows them so before any fight.
        Someone without a sheet is read from the one they would get against the player's character;
        it isn't kept. Best-effort: a turn is told without it."""
        if not callable(getattr(self._ruleset, "looks", None)):
            return {}
        out: dict[str, str] = {}
        try:
            met = await self._store.get_sheet(branch_id, pc_actor_id) if pc_actor_id else None
        except Exception as exc:
            logger.warning("couldn't read the character's sheet for looks: %s", exc)
            return {}
        for a in people:
            if a.actor_id == pc_actor_id:
                continue
            try:
                sheet = await self._store.get_sheet(branch_id, a.actor_id)
                if sheet is None:
                    if not any(await self._store.actor_spec(branch_id, a.actor_id)):
                        continue  # nothing is noted of them, so the game has nothing to say
                    sheet = await self._first_sheet(branch_id, a.actor_id, [met] if met else None)
                if looks := looks_of(self._ruleset, sheet):
                    out[a.actor_id] = looks
            except Exception as exc:
                logger.warning("couldn't read how %r looks: %s", a.actor_id, exc)
        return out

    async def _add_memories(self, branch_id: str, intent_text: str, recall: RecallBundle) -> None:
        """Semantic recall of older beats, into `recall`. The planner doesn't read them, so this
        runs while it plans (D-147): neither waits on the other. Best-effort: never raises."""
        if self._bare or self._semantic_k <= 0:  # off (review: the over-fetch let k=0 through)
            return
        recent_texts = {b.narration for b in recall.recent_beats}
        try:
            vectors = await self._router.embed(
                "embedder", [intent_text], branch_id=branch_id, recorder=self._recorder
            )
            vector = vectors[0] if vectors else None
            if not vector or not any(
                vector
            ):  # empty response or zero-norm (no words) → recall nothing
                return
            # Over-fetch by the recency window: the nearest memories are often beats still IN the
            # window (dropped below), and fetching only k left 0-2 old memories mid-scene
            # (measured, D-75). Old memories are what semantic recall is for.
            hits = await self._store.search(
                branch_id, vector, self._semantic_k + len(recall.recent_beats)
            )
        except Exception as exc:  # best-effort; structured recall stands
            logger.warning("semantic recall failed, using structured recall only: %s", exc)
            # (a model with no embeddings at all is a setting, not a turn gone wrong)
            recall.search_failed = isinstance(exc, ProviderError) and not exc.unsupported
            return
        # Drop recency-window overlaps and byte-identical dupes; semantic recall is for OLD beats.
        seen: set[str] = set()
        for hit in hits:
            if hit.text in recent_texts or hit.text in seen:
                continue
            seen.add(hit.text)
            recall.memories.append(hit.text)
            if len(recall.memories) == self._semantic_k:
                break

    async def run_beat(
        self,
        campaign: Campaign,
        participant_id: str,
        intent_text: str,
        *,
        plan: BeatPlan | None = None,
        action: TurnChoice | None = None,
        modifiers: dict[str, Any] | None = None,
    ) -> BeatResult:
        """Resolve one beat and commit it (narration + extracted state, or a resolved fight). Pass
        `plan` to drive the mechanics gate deterministically without the LLM planner (B9). In a
        fight played turn by turn, the acting character's beat is its `action` (D-112).
        `modifiers` is what the game says bears on the acting character's free-roam checks this
        beat (D-130): the ruleset reads it, the engine does not. A trusted input, like `plan`."""
        ctx = await self._context(campaign, participant_id, intent_text, plan, action, modifiers)
        messages, encounter_events = await self._prepare_narration(campaign, ctx, intent_text)
        role = self._narration_role(ctx, encounter_events)
        stream = self._router.stream(
            role, messages, branch_id=campaign.branch_id, recorder=self._recorder
        )
        narration = "".join([chunk async for chunk in stream]).strip()
        return await self._finish(
            campaign, participant_id, intent_text, narration, ctx, encounter_events
        )

    async def run_beat_stream(
        self,
        campaign: Campaign,
        participant_id: str,
        intent_text: str,
        *,
        plan: BeatPlan | None = None,
        on_commit: Callable[[str], None] | None = None,
        mark_narrated: bool = False,
        on_result: Callable[[BeatResult], None] | None = None,
        on_mechanics: Callable[[BeatMechanics], None] | None = None,
        action: TurnChoice | None = None,
        modifiers: dict[str, Any] | None = None,
    ) -> AsyncIterator[str]:
        """Stream narration to the caller, then extract + commit once the stream ends.

        A beat commits only after the stream completes. If the consumer stops early
        (e.g. Ctrl-C mid-stream) the commit is intentionally skipped: nothing partial
        enters the append-only log, so a resumed session simply never saw that beat.

        Pass `plan` to drive the mechanics gate deterministically without the LLM planner (B9).

        With `mark_narrated`, the stream yields `NARRATION_DONE` once the narration is complete and
        before the beat is extracted and committed (D-71): a server can let its player type while
        the extractor works. The beat still commits only when the stream is read to its end.

        `on_result` receives the beat's `BeatResult` once it is committed (D-98): the check
        results, suggestions, mode, day and new entities a streaming client can show.
        `on_mechanics` receives the checks' outcomes and the beat's mode as soon as they resolve,
        before the narration (D-100) — only when there is something: a check or a fight.
        `action` is the acting character's choice in a fight played turn by turn (D-112).
        """
        ctx = await self._context(campaign, participant_id, intent_text, plan, action, modifiers)
        messages, encounter_events = await self._prepare_narration(campaign, ctx, intent_text)
        if on_mechanics is not None and (ctx.checks or encounter_events is not None):
            on_mechanics(
                BeatMechanics(
                    mode="encounter" if encounter_events is not None else "freeroam",
                    outcomes=_outcomes(ctx),
                )
            )
        role = self._narration_role(ctx, encounter_events)
        collected: list[str] = []
        async for chunk in self._router.stream(
            role, messages, branch_id=campaign.branch_id, recorder=self._recorder
        ):
            collected.append(chunk)
            yield chunk
        if mark_narrated and "".join(collected).strip():  # an empty story fails the beat anyway
            yield NARRATION_DONE
        # a streaming caller learns the commit the MOMENT it's appended — before the post-commit
        # work (memory, reactions), during which a relay could already publish it (D-67 review)
        result = await self._finish(
            campaign,
            participant_id,
            intent_text,
            "".join(collected).strip(),
            ctx,
            encounter_events,
            on_appended=on_commit,
        )
        if on_result is not None:
            on_result(result)

    def _narration_role(self, ctx: _Context, encounter_events: list[DomainEvent] | None) -> str:
        """Which model voices this beat. Conversational beats route through the `dialogue` model
        when it is EXPLICITLY bound (opt-in NPC-speech routing, D-48); combat and everything else
        stay on the `narrator`. Unbound `dialogue` → narrator, so the feature is off by default and
        binding it turns it on. The plan's `intent_class` is the classifier; no plan (no ruleset) →
        narrator, since we can't tell it's dialogue."""
        if (
            encounter_events is None
            and ctx.plan is not None
            and ctx.plan.intent_class == "dialogue"
            and self._router.has_role("dialogue")
        ):
            return "dialogue"
        return "narrator"

    async def _prepare_narration(
        self, campaign: Campaign, ctx: _Context, intent_text: str
    ) -> tuple[list[Message], list[DomainEvent] | None]:
        """Decide free-roam vs combat and build the narrator prompt. When the plan invokes an
        encounter-starting affordance (attack), resolve the whole fight deterministically FIRST
        (no LLM), then narrate its outcome — returning the fight's events for the commit stage."""
        style, env = await self._prompt_style(campaign.branch_id)
        if ctx.fight is not None and ctx.choice is not None:  # a turn in a fight (D-112)
            assert self._ruleset is not None
            started, turns = ctx.fight
            step = take_turn(self._ruleset, started, turns, ctx.pc_actor_id, ctx.choice)
            combatants = fighters_of(started, turns)
            events, traces = await self._fight_events(campaign, ctx, step, combatants)
            ctx.paced_thread = None
            ctx.recall.scene = None  # from before the fight: it knows nothing of who is in it
            ctx.mechanics_traces = traces
            if ctx.recall.character is not None:  # how they stand in the fight, not before it
                state, _, _ = replay_fight(self._ruleset, started, turns)
                now = self._ruleset.sheets(state).get(ctx.pc_actor_id)
                ctx.recall.character.lines = sheet_lines(self._ruleset, now)
            sides = await self._sides(campaign.branch_id, combatants, {})
            messages = build_narrator_messages(
                ctx.recall,
                intent_text,
                pc_actor_id=ctx.pc_actor_id,
                mechanics_traces=traces,
                directives=f"In this fight: {sides}. {_ONLY_THEY} "
                + (
                    "The fight ends — narrate this last exchange and how it ends, honoring these "
                    "outcomes."
                    if ctx.fight_ends
                    else "The fight goes on — narrate this exchange, honoring these outcomes, and "
                    "stop where the player must choose again."
                ),
                style=style,
                env=env,
            )
            return messages, events
        trigger = (
            encounter_trigger(self._ruleset, ctx.plan)
            if (self._ruleset is not None and ctx.plan is not None)
            else None
        )
        if trigger is not None:
            resolved = await self._resolve_encounter(campaign, ctx, trigger)
            if resolved is not None:  # a valid fight formed; otherwise fall through to free-roam
                events, traces = resolved
                ctx.paced_thread = None  # a fight beat names no quiet plot (D-95)
                ctx.recall.scene = None  # the one attacked may not have been in it
                # Surface the fight's deterministic rounds in BeatResult.check_traces too: the
                # encounter path resolves outside the free-roam gate, so without this a combat beat
                # reports 0 checks despite rich mechanics (B9). Extend, don't overwrite — a mixed
                # plan may carry both a free-roam check and the encounter-starting attack.
                ctx.mechanics_traces = [*ctx.mechanics_traces, *traces]
                messages = build_narrator_messages(
                    ctx.recall,
                    intent_text,
                    pc_actor_id=ctx.pc_actor_id,
                    mechanics_traces=[*(c.told for c in ctx.checks), *traces],
                    directives=_opening_words(ctx),
                    style=style,
                    env=env,
                )
                return messages, events
        messages = build_narrator_messages(
            ctx.recall,
            intent_text,
            pc_actor_id=ctx.pc_actor_id,
            mechanics_traces=[c.told for c in ctx.checks],
            directives=ctx.directives,
            style=style,
            env=env,
            paced_thread=ctx.paced_thread,
        )
        return messages, None

    async def _context(
        self,
        campaign: Campaign,
        participant_id: str,
        intent_text: str,
        plan: BeatPlan | None = None,
        action: TurnChoice | None = None,
        modifiers: dict[str, Any] | None = None,
        *,
        preview: bool = False,
    ) -> _Context:
        """Context assembly [1] + (when a ruleset is bound) plan [2] + mechanics gate [3].
        The plan/gate run before any prose streams, so a re-ask replan is still free (docs/13).
        The acting PC is resolved from the SUBMITTING participant (OQ-7 party play): a beat by
        participant P is planned/gated as P's PC — falling back to the campaign's solo PC when P
        has no binding (single-player, or an unseated observer).

        A caller may supply `plan` (docs/18 B9): the DETERMINISTIC path into the mechanics gate — it
        is validated exactly like an LLM plan (affordance fence + D-21 trigger coverage) but the
        model planner is skipped — CI + keyless consumers resolve checks with no LLM."""
        reads_intent = not self._bare and await self._clock_from_intent(campaign.branch_id)
        cue_days, cue_evidence = day_cue(intent_text) if reads_intent else (0, "")
        world_day = await self._store.current_world_time(campaign.branch_id) if cue_days else 0
        pc_actor_id = await self._acting_pc(campaign, participant_id)
        recall = await self._recall(
            campaign.branch_id, intent_text, participant_id, campaign.world_id, pc_actor_id
        )
        recall.character = await self._character_card(campaign.branch_id, pc_actor_id)
        recall.looks = await self._looks(campaign.branch_id, recall.actors, pc_actor_id)
        search = asyncio.create_task(self._add_memories(campaign.branch_id, intent_text, recall))
        try:
            ctx = await self._decided(
                campaign, intent_text, recall, pc_actor_id, plan, action, modifiers, preview
            )
            await search
        finally:
            search.cancel()  # the turn was refused, or stopped: nobody waits for its memories
        if ctx.rest_days and not cue_days:
            world_day = await self._store.current_world_time(campaign.branch_id)
        if ctx.rest_days > cue_days:  # the rules say how long what was done takes (D-155)
            cue_days, cue_evidence = ctx.rest_days, intent_text
        ctx.cue_days, ctx.cue_evidence, ctx.world_day = cue_days, cue_evidence, world_day
        return ctx

    async def _decided(
        self,
        campaign: Campaign,
        intent_text: str,
        recall: RecallBundle,
        pc_actor_id: str,
        plan: BeatPlan | None,
        action: TurnChoice | None,
        modifiers: dict[str, Any] | None,
        preview: bool,
    ) -> _Context:
        """Plan [2] and mechanics [3], once what the engine knows is assembled."""
        # bare = a raw-transcript GM: no threads, no director
        paced = (
            None
            if self._bare
            else await self._paced_thread(campaign.branch_id, recall.active_threads)
        )
        if self._ruleset is None or self._bare:
            if action is not None:
                raise ChoiceRefused("no fight is waiting on a choice")
            if plan is not None:  # can't gate it here — say so, don't silently void it (B9 review)
                logger.warning(
                    "supplied plan ignored: %s, so there is no mechanics gate to drive it (B9)",
                    "no ruleset is bound" if self._ruleset is None else "the engine is --bare",
                )
            return _Context(
                recall=recall,
                pc_actor_id=pc_actor_id,
                paced_thread=paced,
            )
        fight = await self._fight_for(campaign, pc_actor_id, action)
        if fight is not None:  # D-112: this beat is the acting character's turn in a fight
            return _Context(
                recall=recall,
                pc_actor_id=pc_actor_id,
                fight=fight,
                choice=action,
                fight_opens=False,
            )
        if plan is None:
            plan = await self._plan(campaign, intent_text, recall, pc_actor_id)
        else:  # client-supplied plan: validate it (same fence as the LLM plan), skip the model
            affordances = self._ruleset.affordances()
            known = {a.actor_id for a in recall.actors} | ({pc_actor_id} if pc_actor_id else set())
            errors = validate_plan(plan, affordances, known)
            if errors:
                raise PlannerError(f"supplied plan invalid: {'; '.join(errors)}")
        gate = await self._mechanics(
            campaign, plan, recall, pc_actor_id, check_modifiers(modifiers), preview=preview
        )
        return _Context(
            recall=recall,
            plan=plan,
            mechanics_traces=[c.trace for c in gate.checks],
            check_sheets=gate.sheets,
            sheets_read=gate.read,
            preview=preview,
            checks=gate.resolved,
            rest_days=gate.days,
            directives=plan.narration_directives,
            suggestions=plan.suggestions,
            pc_actor_id=pc_actor_id,
            paced_thread=paced,
        )

    async def fight_status(
        self, campaign: Campaign, participant_id: str | None = None
    ) -> EncounterWait | None:
        """The fight waiting on a player's choice (D-112): whose turn it is and their legal actions.
        With a participant, the fight their character is in; without, the first fight any of the
        campaign's characters is in. None when there is none."""
        if self._ruleset is None:
            return None
        if participant_id is not None:
            pc = await self._store.pc_for_participant(campaign.campaign_id, participant_id)
            pcs = [pc] if pc else []
        else:
            pcs = list(await self._store.campaign_pcs(campaign.campaign_id))
        for pc in pcs:
            fight = await self._open_fight_of(campaign.branch_id, pc)
            if fight is None:
                continue
            started, turns = fight
            state, _, _ = replay_fight(self._ruleset, started, turns)
            current = self._ruleset.current_actor(state)
            if current is not None:
                return EncounterWait(
                    encounter_id=started["encounter_id"],
                    actor_id=current,
                    legal_actions=self._ruleset.legal_actions(state, current),
                    participant_id=await self._player_of(campaign, current),
                    acts=turn_acts(self._ruleset, state, current),
                    view=fight_view(self._ruleset, state),
                )
        return None

    async def _player_of(self, campaign: Campaign, actor_id: str) -> str | None:
        """The participant seated on `actor_id` in this campaign, or None."""
        for seat in await self._store.pc_seats(campaign.campaign_id):
            if await self._store.pc_for_participant(campaign.campaign_id, seat) == actor_id:
                return seat
        return None

    def _bound_to(self, started: dict[str, Any], log: list[dict[str, Any]]) -> set[str]:
        """Who an open fight still holds (D-114): every combatant, less the player characters who
        left it (beaten or away) while it went on. Those are free to play on; their sheets were
        committed as they left. A ruleset that doesn't say who stands holds everyone to the end,
        and so does a fight this engine's ruleset can't replay."""
        return still_held(self._ruleset, started, log)

    async def abandon_fight(
        self, campaign: Campaign, participant_id: str | None = None
    ) -> str | None:
        """End a fight played turn by turn without deciding it (D-114): the game's way out of a
        fight nobody wants to finish. The combatants keep their sheets as the fight left them (harm
        taken stays; no winner, no wound claims, no loot, no advancement), the fight closes
        (`EncounterEnded` with `abandoned`), and the world's rules react. With a participant, the
        fight their character is in; without, the first one any of the campaign's characters is
        in. Returns the encounter id, or None when there was no such fight. Not a beat."""
        if self._ruleset is None:
            return None
        if participant_id is not None:
            pc = await self._store.pc_for_participant(campaign.campaign_id, participant_id)
            pcs = [pc] if pc else []
        else:
            pcs = list(await self._store.campaign_pcs(campaign.campaign_id))
        for pc in pcs:
            fight = await self._open_fight_of(campaign.branch_id, pc)
            if fight is None:
                continue
            started, turns = fight
            encounter_id = str(started["encounter_id"])
            cause = ruleset_cause(encounter_id)
            events: list[DomainEvent] = []
            try:
                state, _, _ = replay_fight(self._ruleset, started, turns)
                held = self._bound_to(started, turns)
                events = [
                    sheet_updated(
                        actor_id=a,
                        sheet=leaving_sheet(self._ruleset, state, a),
                        ruleset_id=self._ruleset.id,
                        caused_by=cause,
                    )
                    for a in sorted(self._ruleset.sheets(state))
                    if a in held  # one who left earlier has had its own sheet since (D-114)
                ]
            except Exception:
                # A fight that can't be rebuilt (begun under older rules) can still be closed: it
                # ends with the sheets its combatants had before it, the way out of last resort.
                logger.warning("fight %s doesn't replay; abandoned without sheets", encounter_id)
            events.append(
                encounter_ended(
                    encounter_id=encounter_id, outcome={"abandoned": True}, caused_by=cause
                )
            )
            events.append(
                mode_changed(
                    from_mode="encounter",
                    to_mode="freeroam",
                    cause="fight abandoned",
                    caused_by=CausedBy(kind="system"),
                )
            )
            async with self._react_lock(campaign.branch_id):
                try:
                    commit = await self._store.append_fight_beat(
                        campaign.branch_id, encounter_id, len(turns), events
                    )
                except ValueError as exc:  # a turn landed meanwhile: the caller may ask again
                    raise ChoiceRefused(str(exc)) from exc
                await self._react_pass(campaign.branch_id, commit.commit_id, events)
            return encounter_id
        return None

    async def _open_fight_of(
        self, branch_id: str, actor_id: str
    ) -> tuple[dict[str, Any], list[dict[str, Any]]] | None:
        """The open turn-by-turn fight `actor_id` is a combatant in, or None (D-112). A fight begun
        under another ruleset than this engine's can't be replayed here: refused, not guessed. A
        player character who left a fight that goes on without it is no longer in it (D-114)."""
        if not actor_id:
            return None
        for started, turns in await self._store.open_encounters(branch_id):
            if actor_id in {c.actor_id for c in fighters_of(started, turns)}:
                rid = started.get("ruleset_id")
                if rid and self._ruleset is not None and rid != self._ruleset.id:
                    raise ChoiceRefused(
                        f"this fight was begun under {rid}, not this campaign's {self._ruleset.id}"
                    )
                if actor_id in self._bound_to(started, turns):
                    return started, turns
        return None

    async def _fight_for(
        self, campaign: Campaign, pc_actor_id: str, action: TurnChoice | None
    ) -> tuple[dict[str, Any], list[dict[str, Any]]] | None:
        """The open fight this beat is a turn of (D-112), or None for an ordinary beat. A character
        in a fight acts only through its `action`: a beat without one is refused with the legal
        actions, and an action with no fight to play it in is refused too. A player whose
        character isn't in a fight plays on as usual."""
        assert self._ruleset is not None
        opened = await self._open_fight_of(campaign.branch_id, pc_actor_id)
        if opened is None:
            if action is not None:
                raise ChoiceRefused("no fight is waiting on your character's choice")
            return None
        started, turns = opened
        if action is None:
            state, _, _ = replay_fight(self._ruleset, started, turns)
            current = self._ruleset.current_actor(state)
            if current == pc_actor_id:
                legal = self._ruleset.legal_actions(state, current)
                raise ChoiceRefused(
                    "your character is in a fight: choose one of its actions", legal
                )
            raise ChoiceRefused(
                "your character is in a fight, and it is another's move", waiting_on=current
            )
        return opened

    async def _fight_events(
        self, campaign: Campaign, ctx: _Context, step: Any, combatants: list[Combatant]
    ) -> tuple[list[DomainEvent], list[str]]:
        """A turn-by-turn fight's step as committable events and narrator traces (D-112): with a
        decided fight's lasting consequences, or what it now waits on."""
        events = list(step.events)
        if step.outcome is not None:
            events += await self._combat_consequences(
                campaign.branch_id,
                step.outcome,
                combatants,
                frozenset(step.released),
                made_names=ctx.made_names,
            )
            ctx.fight_ends, ctx.waiting = True, None
        else:
            ctx.fight_ends = False
            ctx.waiting = EncounterWait(
                encounter_id=step.encounter_id,
                actor_id=step.waiting_on,
                legal_actions=step.legal_actions,
                participant_id=await self._player_of(campaign, step.waiting_on),
                acts=step.acts,
                view=step.view,
            )
        names = {a.actor_id: a.name for a in await self._store.list_actors(campaign.branch_id)}
        names |= ctx.made_names  # a foe this beat made isn't in the store until it commits
        traces = fight_lines(step.events, names)
        ctx.fight_outcomes = _fight_outcomes(step.events, ctx.pc_actor_id)
        if step.outcome is not None:
            traces.append(outcome_line(step.outcome.winner_team, combatants, names))
        return events, traces

    async def _acting_pc(self, campaign: Campaign, participant_id: str) -> str:
        """The PC the submitting participant drives (OQ-7). If the participant is bound, that's it.
        If unbound, fall back to the campaign's PC ONLY when the campaign is SOLO (exactly one PC)
        — in a PARTY an unbound participant must NOT silently drive another player's PC (cross-phase
        review P7xP2/P3); the beat is refused so they must `uro campaign join` first."""
        pc = await self._store.pc_for_participant(campaign.campaign_id, participant_id)
        if pc:
            return pc
        # Unbound participant. Decide by how many PCs the campaign has:
        pcs = await self._store.campaign_pcs(campaign.campaign_id)
        if len(pcs) == 1:
            # SOLO fallback — the one PC is safe to act as, unless this participant had a
            # character here that was released: then the one PC is someone else's (D-141)
            if await self._store.has_seat(campaign.campaign_id, participant_id):
                raise UnboundParticipantError(
                    f"participant {participant_id!r} no longer has a character in this campaign"
                )
            return pcs[0]
        if len(pcs) >= 2:  # PARTY — refuse rather than silently drive another player's PC
            raise UnboundParticipantError(
                f"participant {participant_id!r} has no PC in this party campaign — "
                f"run `uro campaign join` to bind one before taking a turn"
            )
        return ""  # no PC bound at all (a Phase-1 / narration-only campaign) — act with no PC

    async def _resolve_ref(self, branch_id: str, ref: str) -> str:
        """A plan actor/target ref → a KNOWN actor id, or "" if unresolvable. A known id passes
        through; a NAME the planner emitted ("Cass") is entity-resolved via find_actor_by_name
        (which canonicalizes internally, like the extractor/Chronicler). Never mints an actor."""
        if not ref:
            return ""
        if await self._store.get_actor(branch_id, ref) is not None:
            return ref
        match = await self._store.find_actor_by_name(branch_id, ref)
        return match.actor_id if match is not None else ""

    async def preview_beat(
        self,
        campaign: Campaign,
        participant_id: str,
        intent_text: str,
        *,
        plan: BeatPlan | None = None,
    ) -> list[DomainEvent]:
        """Dry-run a beat (docs/09 creator loop): run the full pipeline — plan, narrate, extract —
        but DO NOT commit. Returns the would-be events for inspection (the event diff). Nothing
        enters the append-only log, so the campaign state is untouched. Its dice are its own, never
        the ones the real beat will roll (D-140). Pass `plan` for B9."""
        ctx = await self._context(campaign, participant_id, intent_text, plan, preview=True)
        messages, encounter_events = await self._prepare_narration(campaign, ctx, intent_text)
        role = self._narration_role(ctx, encounter_events)
        stream = self._router.stream(
            role, messages, branch_id=campaign.branch_id, recorder=self._recorder
        )
        narration = "".join([chunk async for chunk in stream]).strip()
        events, _, beat_id = await self._beat_events(
            campaign, participant_id, intent_text, narration, ctx, encounter_events
        )
        days = await self._days_passed(campaign, participant_id, ctx, encounter_events)
        if days:  # the would-be advance (D-77) — its own commit in a real beat, nothing here
            events.append(
                time_advanced(
                    from_day=ctx.world_day,
                    to_day=ctx.world_day + days,
                    reason="play",
                    evidence=ctx.cue_evidence,
                    beat_id=beat_id,
                    caused_by=CausedBy(
                        kind="player_action", participant_id=participant_id, beat_id=beat_id
                    ),
                )
            )
        return events

    async def _finish(
        self,
        campaign: Campaign,
        participant_id: str,
        intent_text: str,
        narration: str,
        ctx: _Context,
        encounter_events: list[DomainEvent] | None = None,
        on_appended: Callable[[str], None] | None = None,
    ) -> BeatResult:
        events, extracted_n, beat_id = await self._beat_events(
            campaign, participant_id, intent_text, narration, ctx, encounter_events
        )
        threads_before = await self._thread_states(campaign.branch_id)
        if ctx.fight is not None:  # a fight turn commits only if nobody played it meanwhile
            started, turns = ctx.fight
            try:
                commit = await self._store.append_fight_beat(
                    campaign.branch_id, started["encounter_id"], len(turns), events
                )
            except ValueError as exc:
                raise ChoiceRefused(str(exc)) from exc
        else:
            commit = await self._store.append_beat(
                campaign.branch_id, events, sheets_read=_sheets_relied_on(ctx, events)
            )
        if on_appended is not None:
            on_appended(commit.commit_id)
        if not self._bare:
            await self._remember(
                campaign.branch_id,
                commit.commit_id,
                narration,
                [a.actor_id for a in ctx.recall.actors],
                intent=intent_text,
            )
            # Reaction Layer (docs/17, D-33): after the beat commits, a post-beat pass reads the
            # just-committed state and commits any consequences as a SEPARATE caused_by=module
            # beat. Runs once per trigger; only its counter changes cascade further — bounded,
            # to CounterChanged-triggered rules (C6, D-54). It is
            # exception-isolated (react() never raises) — the beat is already durable.
            await self.react(campaign, commit.commit_id, events)
            await self._pass_time(campaign, participant_id, ctx, beat_id, encounter_events)
        threads_changed = await self._threads_changed(campaign.branch_id, threads_before, events)
        await self._award_plots(campaign, threads_changed)
        return BeatResult(
            beat_id=beat_id,
            narration=narration,
            commit_id=commit.commit_id,
            extracted=extracted_n,
            checks=len(ctx.mechanics_traces),
            check_traces=ctx.mechanics_traces,
            suggestions=ctx.suggestions,
            mode="encounter" if encounter_events is not None else "freeroam",
            world_day=await self._day_after(campaign.branch_id, ctx.world_day),
            created=_created(events),
            outcomes=_outcomes(ctx),
            threads_changed=threads_changed,
            encounter=ctx.waiting,
            choices=await self._choices(campaign.branch_id, ctx.pc_actor_id),
            cues=_cues(events),
            degraded=ctx.degraded,
        )

    async def _award_plots(self, campaign: Campaign, changed: list[ThreadChange]) -> None:
        """What the plots this beat finished are worth to this campaign's characters (D-157), by the
        ruleset's own growth, as a commit of its own. A character in a fight is passed over: the
        fight holds its sheet. Never raises: the beat is already durable."""
        done = [t for t in changed if t.to_state == "resolved"]
        if self._ruleset is None or not done:
            return
        try:
            awards = [
                a
                for t in done
                if (a := award_for(self._ruleset, {"thread_id": t.thread_id, "stakes": t.stakes}))
            ]
            if not awards:
                return
            branch = campaign.branch_id
            held = {
                a
                for s, log in await self._store.open_encounters(branch)
                for a in self._bound_to(s, log)
            }
            for pc in await self._store.campaign_pcs(campaign.campaign_id):
                sheet = None if pc in held else await self._store.get_sheet(branch, pc)
                if sheet is None:
                    continue
                new = sheet
                for award in awards:
                    new = self._ruleset.progression(new, award)
                if new != sheet:
                    await self._store.append_beat(
                        branch,
                        [
                            sheet_updated(
                                actor_id=pc,
                                sheet=new,
                                ruleset_id=self.ruleset_id,
                                caused_by=CausedBy(kind="ruleset"),
                            )
                        ],
                        sheets_read={pc: sheet},
                    )
        except Exception as exc:
            logger.warning("a finished plot's award wasn't given; the beat stands: %s", exc)

    async def _choices(self, branch_id: str, actor_id: str) -> list[Choice]:
        """The acting character's pending choices after a beat (D-113); none without a ruleset."""
        if self._ruleset is None or not actor_id:
            return []
        try:
            return pending_choices(self._ruleset, await self._store.get_sheet(branch_id, actor_id))
        except Exception as exc:  # a ruleset's own fault must not fail an already-durable beat
            logger.warning("couldn't read %r's pending choices: %s", actor_id, exc)
            return []

    async def _thread_states(self, branch_id: str) -> dict[str, str] | None:
        """Every thread's state, for the beat's `threads_changed` (D-103); None if the read fails
        (the beat goes on: it is only a client's convenience)."""
        try:
            return {t.thread_id: t.state for t in await self._store.list_threads(branch_id)}
        except Exception as exc:
            logger.warning("couldn't read the threads before a beat: %s", exc)
            return None

    async def _threads_changed(
        self, branch_id: str, before: dict[str, str] | None, events: list[DomainEvent]
    ) -> list[ThreadChange]:
        """The threads whose state moved between before the beat and after it, its reactions
        and its days (D-103). A thread the beat's own narration created is in `created`, not
        here; one its reactions created is here (from_state \"\"). Never fails the beat."""
        if before is None:
            return []
        try:
            after = await self._store.list_threads(branch_id)
        except Exception as exc:
            logger.warning("couldn't read the threads after a beat: %s", exc)
            return []
        own = {c.id for c in _created(events) if c.kind == "thread"}
        return [
            ThreadChange(
                thread_id=t.thread_id,
                stakes=t.stakes,
                from_state=before.get(t.thread_id, ""),
                to_state=t.state,
            )
            for t in after
            if before.get(t.thread_id) != t.state and t.thread_id not in own
        ]

    async def _day_after(self, branch_id: str, fallback: int) -> int:
        """The branch's day once the beat is committed, for its result (D-98). The beat is durable
        by now, so a failed read must not turn it into a reported failure: fall back."""
        try:
            return await self._store.current_world_time(branch_id)
        except Exception as exc:
            logger.warning("couldn't read the day after a committed beat: %s", exc)
            return fallback

    async def react(
        self, campaign: Campaign, trigger_commit_id: str, trigger_events: list[DomainEvent]
    ) -> None:
        """The post-commit Reaction pass (docs/17, D-33): evaluate the world's pack rules against
        the just-committed state and commit any consequences as a SEPARATE caused_by=module beat.
        Fired from _finish (free-roam/combat) AND the Chronicler outcome path (external deaths →
        reactions, the P5 war-story premise) — the ONE reaction entry point for any committed beat.

        Best-effort by contract: the trigger beat is ALREADY durably committed, so this NEVER raises
        — any error (budget, load, a transient store fault) is logged and the beat stands (mirrors
        _remember). Reactions are consequences, not the beat itself.

        Reads state as of the trigger commit (right after append_beat). The per-branch `_react_lock`
        serializes concurrent passes IN-PROCESS so `adjust_counter`'s read-modify-write can't lose
        an increment across the un-arbitered Chronicler POST path or a multi-connection participant
        (computation-tier review, D-34); another process's write is caught at the commit
        (`expected_head`, D-139). Its whole effect is committed as events, so replay/fork
        re-applies them verbatim and this is never re-run (cf. distill).
        """
        async with self._react_lock(campaign.branch_id):
            await self._react_pass(campaign.branch_id, trigger_commit_id, trigger_events)

    async def _react_pass(
        self, branch_id: str, trigger_commit_id: str, trigger_events: list[DomainEvent]
    ) -> None:
        """react()'s body, for a caller that already holds the branch's react lock (the time paths,
        D-80: a TimeAdvanced commit is a trigger like any other). Never raises."""
        try:
            raw = await self._store.world_rule_pack(branch_id)
            if not raw:  # no-rules short-circuit — a rule-less world pays ~nothing per beat
                return
            pack = RulePack(**raw)  # a bad/incompatible pack (e.g. version) → caught, disabled
            if not pack.rules:
                return
            world_day = await self._store.current_world_time(branch_id)

            async def fire() -> list[FiredAction]:
                return await evaluate_rules(
                    self._store,
                    branch_id,
                    rules=pack.rules,
                    trigger_events=trigger_events,
                    world_day=world_day,
                )

            done = await self._consequences(branch_id, fire, trigger_commit_id, "reaction pass")
            if done is not None:
                await self._cascade(branch_id, pack, *done, world_day)
        except Exception as exc:  # the trigger is durable — a reaction fault must not fail it
            logger.warning("reaction pass failed; the commit stands, no reactions: %s", exc)

    async def _consequences(
        self,
        branch_id: str,
        fire: Callable[[], Awaitable[list[FiredAction]]],
        trigger_commit: str,
        what: str,
    ) -> tuple[list[DomainEvent], str] | None:
        """Work out what the world's rules do and commit it: (events, commit id), or None when
        nothing fires. A counter is written as its new value, so this commits only at the head it
        was worked out from, and does it again when another writer got in first (D-139): it is
        deterministic and costs no model call."""
        for _ in range(_STALE_TRIES):
            branch = await self._store.get_branch(branch_id)
            fired = await fire()
            if not fired:
                return None
            result = await run_rules_gauntlet(
                self._store, branch_id, fired, trigger_commit=trigger_commit
            )
            _log_drops(what, result)
            if not result.events:
                return None
            try:
                commit = await self._store.append_beat(
                    branch_id,
                    result.events,
                    expected_head=branch.head_commit if branch is not None else None,
                )
            except StaleStateError:
                continue
            return result.events, commit.commit_id
        raise StaleStateError(f"the branch kept moving; gave up after {_STALE_TRIES} tries")

    async def _cascade(
        self,
        branch_id: str,
        pack: RulePack,
        events: list[DomainEvent],
        commit_id: str,
        world_day: int,
    ) -> None:
        """C6 (D-54): the bounded, fail-closed reaction cascade. After a module pass commits, the
        rules TRIGGERED BY `CounterChanged` evaluate against that pass's counter changes, and their
        consequences commit as the next module beat — up to `_MAX_CASCADE_HOPS`; anything still
        firing past the cap is dropped and logged (a two-rule ping-pong terminates).

        Only CounterChanged-triggered rules take part, against only counter changes: a player beat
        never carries `CounterChanged` (the reaction gauntlet is its sole emitter), so no rule that
        predates C6 can fire in a hop — every existing pack behaves exactly as before. Runs under
        the caller's `_react_lock`; each hop's ids are keyed to the previous hop's commit, and the
        whole effect is events, so replay/fork never re-run it."""
        rules = [r for r in pack.rules if r.trigger.event == "CounterChanged"]
        hop = 0
        while rules:
            changes = [e for e in events if e.event_type == "CounterChanged"]
            if not changes:
                return

            async def fire(changes: list[DomainEvent] = changes) -> list[FiredAction]:
                return await evaluate_rules(
                    self._store, branch_id, rules=rules, trigger_events=changes, world_day=world_day
                )

            if hop == _MAX_CASCADE_HOPS:  # fail closed: stop, and say what didn't run
                dropped = await fire()
                if dropped:
                    logger.warning(
                        "reaction cascade stopped at %d hops; dropped %d further action(s) from %s",
                        hop,
                        len(dropped),
                        ", ".join(sorted({f.rule_id for f in dropped})),
                    )
                return
            hop += 1
            done = await self._consequences(
                branch_id, fire, commit_id, f"reaction cascade hop {hop}"
            )
            if done is None:
                return
            events, commit_id = done

    def _react_lock(self, branch_id: str) -> asyncio.Lock:
        lock = self._react_locks.get(branch_id)
        if lock is None:
            lock = self._react_locks[branch_id] = asyncio.Lock()
        return lock

    async def append_and_react(self, campaign: Campaign, events: list[DomainEvent]) -> Commit:
        """Commit authored events AND run the Reaction Layer over them — the one-call path an
        embedder wants (gap-report B1, hit by all four games). `store.append_beat` commits but never
        runs rules; only run_beat and the server outcome route did. Callers that authored events
        directly (musters, thread/lifecycle events, a library Chronicler ingest) had to remember a
        second `engine.react(...)` call, and forgetting it silently killed every pack rule. Returns
        the Commit. react() is exception-isolated, so a reaction fault never fails the commit."""
        commit = await self._store.append_beat(campaign.branch_id, events)
        await self.react(campaign, commit.commit_id, events)
        return commit

    async def remember_participant(
        self,
        campaign: Campaign,
        participant_id: str,
        text: str,
        *,
        key: str | None = None,
        pinned: bool = False,
        entity_refs: list[str] | None = None,
    ) -> str:
        """Record a player's out-of-world note (docs/18 B8) — knowledge that belongs to the
        PARTICIPANT and survives a fork (time-loop / roguelike / NG+). It is NOT an event and NOT
        canon: it only ever surfaces to the narrator as the player's private recollection, and a
        fork never copies or resets it (it's keyed on the world, not the branch). Deliberately
        opt-in (the author flags a fact as carry-worthy); returns the dedup key used."""
        return await self._store.participant_remember(
            participant_id,
            campaign.world_id,
            text,
            key=key,
            pinned=pinned,
            entity_refs=entity_refs,
        )

    async def agenda_tick(self, branch_id: str, days: int, *, reason: str = "time-skip") -> None:
        """The downtime/agenda pass (docs/17 INC-4, D-33): advance in-fiction time on `branch_id`,
        then fire the world's AGENDA rules whose cadence boundary the skip crossed — off-screen
        faction/actor movement (edges, rumors) during downtime. Agenda events commit as a SEPARATE
        caused_by=module beat after the TimeAdvanced commit (decided-OQ #1: separate ordered beat).
        Deterministic: no wall-clock (day derived from the log), no ambient random; the whole
        effect is events, so replay never re-runs it. No LLM — safe to run without a provider."""
        # the primary durable action; `reason` says why (a fork's skip says so — an in-place one
        # used to be recorded as "time-skip on fork" too, live run 2026-10-31)
        skip_commit = await self._store.time_skip(branch_id, days, reason=reason)
        # The downtime, reaction and agenda passes are best-effort over the already-committed skip
        # — like react(), a fault here must not fail the skip (which stands). Under the same
        # per-branch lock so their read-modify-writes don't interleave with a concurrent react()
        # (D-34 review).
        async with self._react_lock(branch_id):
            try:
                await self._downtime(branch_id, days)
            except Exception as exc:
                logger.warning("downtime failed; the time-skip stands, no rest: %s", exc)
            await self._time_passed(branch_id, skip_commit)

    async def _time_passed(self, branch_id: str, commit: Commit) -> None:
        """After a commit that moved the clock (a skip, an intent's days, a game's pass_time): the
        world's rules react to its TimeAdvanced (D-80 — a trigger like any other, so a rule on
        `TimeAdvanced` fires on every path that moves time), then the agendas whose cadence the new
        days cross fire. The days are read from the commit's own TimeAdvanced — the branch lock
        picked them; a day read before the commit could be stale under a concurrent advance. The
        caller holds the react lock. Never raises: the clock's commit is durable."""
        try:
            detail = await self._store.commit_detail(commit.world_id, commit.commit_id)
            events = [
                DomainEvent(
                    event_id=e.event_id,
                    event_type=e.event_type,
                    entity_refs=e.entity_refs,
                    world_time=WorldTime(**e.world_time),
                    caused_by=CausedBy.model_validate(e.caused_by),
                    payload=e.payload,
                )
                for e in (detail.events if detail else [])
            ]
            advanced = next((e.payload for e in events if e.event_type == "TimeAdvanced"), None)
            if advanced is None:
                logger.warning("commit %s moved no time; no reactions, no agendas", commit)
                return
        except Exception as exc:
            logger.warning("couldn't read the time commit; the time passed stands: %s", exc)
            return
        await self._react_pass(branch_id, commit.commit_id, events)
        await self._agenda_pass(
            branch_id, int(advanced["from_day"]), int(advanced["to_day"]), commit.commit_id
        )

    async def pass_time(
        self,
        campaign: Campaign,
        days: int,
        *,
        reason: str = "game",
        evidence: str = "",
        caused_by: CausedBy | None = None,
        based_on_day: int | None = None,
    ) -> Commit | None:
        """A game moves the clock in play (D-80): one TimeAdvanced of `days` on the campaign's
        branch as its own commit, then the world's rules react to it and the agendas the new days
        cross fire — what an intent that passes days does (D-77), for a game that decides time
        itself (a button, a turn that is an hour, its own calendar). Not a time-skip: no downtime,
        no adaptation header (use `agenda_tick` for that). With `based_on_day`, nothing commits
        unless the branch is still on that day (compare-and-set) and None is returned. The reason
        defaults to `game` (an intent's days are `play`, a skip `time-skip`), so a rule can tell
        them apart; the cause defaults to `system` (a host's own write) — pass a `player_action`
        cause for a player's. Time the player's own beat already narrated should be passed as
        reason `play` with a `player_action` cause: only that pair stays off the next beat's
        TIME PASSED line (D-84); any other advance is time the turns didn't show.
        Unlike the intent cue, no cap: the caller is the game, in process."""
        if days <= 0:
            raise ValueError("days must be positive")
        cause = caused_by or CausedBy(kind="system")
        async with self._react_lock(campaign.branch_id):
            commit = await self._store.advance_day(
                campaign.branch_id,
                based_on_day=based_on_day,
                days=days,
                reason=reason,
                evidence=evidence,
                caused_by=cause,
                beat_id=cause.beat_id,
            )
            if commit is not None:
                await self._time_passed(campaign.branch_id, commit)
        return commit

    async def set_thread_state(
        self,
        campaign: Campaign,
        thread_id: str,
        state: str,
        *,
        caused_by: CausedBy | None = None,
    ) -> Commit:
        """A game moves a plot through its lifecycle (D-102): one ThreadStateChanged on the
        campaign's branch as its own commit, then the world's rules react to it — what a rule's
        `set_thread_state` or the extractor's resolution (D-52) does, for a game that decides when
        a plot opens, sleeps or ends. Any thread, authored or made in play: the game's call. The
        cause defaults to `system` (a host's own write). KeyError for an unknown thread;
        ValueError for an unknown state or the one it already has."""
        if state not in get_args(ThreadState):
            raise ValueError(f"unknown thread state {state!r}; one of {get_args(ThreadState)}")
        current = {t.thread_id: t for t in await self._store.list_threads(campaign.branch_id)}
        if thread_id not in current:
            raise KeyError(thread_id)
        if current[thread_id].state == state:
            raise ValueError(f"thread {thread_id!r} is already {state}")
        event = thread_state_changed(
            thread_id=thread_id,
            to_state=cast(ThreadState, state),
            from_state=current[thread_id].state,
            caused_by=caused_by or CausedBy(kind="system"),
        )
        async with self._react_lock(campaign.branch_id):
            commit = await self._store.append_beat(campaign.branch_id, [event])
            await self._react_pass(campaign.branch_id, commit.commit_id, [event])
        return commit

    async def _agenda_pass(
        self, branch_id: str, from_day: int, to_day: int, trigger_commit: str
    ) -> None:
        """Fire the world's agenda rules whose cadence boundary (from_day, to_day] crosses, as one
        caused_by=module beat after the commit that moved the clock. Shared by every path that moves
        the clock (`_time_passed`). Never raises: the clock's commit is already durable. The caller
        holds the branch's react lock."""
        try:
            raw = await self._store.world_rule_pack(branch_id)
            if not raw:
                return
            pack = RulePack(**raw)
            if not pack.agendas:
                return

            async def fire() -> list[FiredAction]:
                return await evaluate_agendas(
                    self._store, branch_id, agendas=pack.agendas, from_day=from_day, to_day=to_day
                )

            done = await self._consequences(branch_id, fire, trigger_commit, "agenda tick")
            if done is not None:
                await self._cascade(branch_id, pack, *done, to_day)
        except Exception as exc:  # the clock's commit is durable — an agenda fault must not fail it
            logger.warning("agenda pass failed; the time passed stands, no agendas: %s", exc)

    async def _days_passed(
        self,
        campaign: Campaign,
        participant_id: str,
        ctx: _Context,
        encounter_events: list[DomainEvent] | None,
    ) -> int:
        """The days this beat moves the clock (D-77): the intent's cue, for a free-roam beat by the
        one seated player — a participant bound to a PC, on a branch with no other. A fight passes
        no day; neither does a party's beat — one player's night isn't the table's (merging a
        round's turns needs arbiter state the engine can't see, D-31), so a party passes time with
        an explicit skip — nor a beat by someone without a seat (an unbound co-player driving the
        solo PC, anyone on a campaign with no PC)."""
        # A rest the rules gave is time passed whatever else the turn held, and whoever spoke for
        # the character (D-160): its sheet is committed, so the night behind it is too
        days = ctx.cue_days if encounter_events is None else ctx.rest_days
        if not days:
            return 0
        if (
            not ctx.rest_days
            and await self._store.pc_for_participant(campaign.campaign_id, participant_id) is None
        ):
            logger.info("no seat: the intent's %d day(s) aren't recorded (D-77)", ctx.cue_days)
            return 0
        if len(await self._store.campaign_pcs(campaign.campaign_id)) > 1:
            logger.info("party play: the intent's %d day(s) aren't recorded (D-77)", ctx.cue_days)
            return 0
        return days

    async def _pass_time(
        self,
        campaign: Campaign,
        participant_id: str,
        ctx: _Context,
        beat_id: str,
        encounter_events: list[DomainEvent] | None,
    ) -> None:
        """Time passed in play (D-77): after the beat and its reactions commit, move the clock by
        the days the intent passed, as its own TimeAdvanced commit caused by the player — only if
        the branch is still on the day the beat began (a concurrent skip or advance wins, and this
        commits nothing) — then the world's rules and agendas run on it (`_time_passed`). No
        downtime: a night in play isn't a ruleset's rest (that stays with explicit skips,
        D-63/D-76). Never raises: the beat is already durable."""
        try:
            days = await self._days_passed(campaign, participant_id, ctx, encounter_events)
            if not days:
                return
            async with self._react_lock(campaign.branch_id):
                commit = await self._store.advance_day(
                    campaign.branch_id,
                    based_on_day=ctx.world_day,
                    days=days,
                    reason="play",
                    evidence=ctx.cue_evidence,
                    beat_id=beat_id,
                    caused_by=CausedBy(
                        kind="player_action", participant_id=participant_id, beat_id=beat_id
                    ),
                )
                if commit is None:
                    logger.info("the clock moved during the beat; its %d day(s) aren't added", days)
                    return
                await self._time_passed(campaign.branch_id, commit)
                if ctx.rest_days:  # a night the rules know as rest: everyone else has it too
                    await self._downtime(campaign.branch_id, ctx.rest_days, but=ctx.pc_actor_id)
        except Exception as exc:
            logger.warning("time passed in play wasn't recorded; the beat stands: %s", exc)

    async def rest(self, campaign: Campaign, days: int, actor_id: str = "") -> None:
        """Days a character's own rest took, outside a turn (D-155): the clock moves, the world
        answers, and everyone but `actor_id`, who has rested already, has the same downtime."""
        await self.pass_time(campaign, days, reason="rest")
        async with self._react_lock(campaign.branch_id):
            await self._downtime(campaign.branch_id, days, but=actor_id)

    async def _downtime(self, branch_id: str, days: int, *, but: str = "") -> None:
        """Downtime (D-63): each of the bound ruleset's sheets on the branch after `days` of rest —
        the ruleset decides what that means (Uro Pool clears strain; others may change nothing).
        One commit, caused by the ruleset. No ruleset bound → nothing to rest."""
        if self._ruleset is None:
            return
        rows = (await self._store.query_across([branch_id], ["sheets"]))[branch_id]["sheets"]
        # A combatant in a fight played turn by turn rests when the fight is over: its sheet is
        # the fight's until then, and resting it now would be undone when it ends (D-112 review)
        fighting = {
            actor_id
            for started, log in await self._store.open_encounters(branch_id)
            for actor_id in self._bound_to(started, log)
        }
        events = []
        for row in rows:
            if row.get("ruleset_id") != self._ruleset.id:
                continue  # another ruleset's (or an untagged legacy) sheet isn't this one's to rest
            if row["actor_id"] in fighting or row["actor_id"] == but:
                continue
            try:
                after = self._ruleset.downtime(row["sheet"], days)
            except Exception:  # one sheet the ruleset can't read doesn't stop the others' rest
                logger.warning("downtime skipped for %s: its sheet doesn't read", row["actor_id"])
                continue
            if after is not None and after != row["sheet"]:
                events.append(
                    sheet_updated(
                        actor_id=row["actor_id"],
                        sheet=after,
                        ruleset_id=self._ruleset.id,
                        caused_by=CausedBy(kind="ruleset"),
                    )
                )
        if events:
            rested = {e.payload["actor_id"] for e in events}
            await self._store.append_beat(
                branch_id,
                events,
                sheets_read={r["actor_id"]: r["sheet"] for r in rows if r["actor_id"] in rested},
            )

    async def _beat_events(
        self,
        campaign: Campaign,
        participant_id: str,
        intent_text: str,
        narration: str,
        ctx: _Context,
        encounter_events: list[DomainEvent] | None,
    ) -> tuple[list[DomainEvent], int, str]:
        """Build a beat's committable events (shared by run and dry-run). Runs the extractor for
        a free-roam beat; wraps a resolved fight for a combat beat. Does NOT commit."""
        if not narration:
            raise EmptyNarrationError(
                f"provider produced no narration for a beat by {participant_id}"
            )
        beat_id = new_id()
        if ctx.recall.search_failed:
            ctx.degraded.append("recall")
        # What this beat's free-roam checks did to sheets (a push's strain, XP on a miss) — the
        # ruleset's own result, committed like an encounter's final sheets (D-61)
        ruleset_cause = CausedBy(kind="ruleset", beat_id=beat_id)
        # (An NPC's first sheet, built so its check could roll, is NOT committed here: the check
        # changes nothing of an NPC's, and a sheet fixed now would ignore a danger word the story
        # gives it later. A fight in this beat commits it, as the sheet the NPC entered with.)
        check_events = [
            check_resolved(
                actor_id=c.actor_id,
                affordance=c.affordance,
                outcome=c.result.outcome,
                trace=c.result.trace,
                player_view=c.result.player_view,
                caused_by=ruleset_cause,
                modifiers=c.modifiers,
            )
            for c in ctx.checks
        ] + [
            sheet_updated(
                actor_id=actor_id,
                sheet=sheet,
                ruleset_id=self.ruleset_id,
                caused_by=ruleset_cause,
            )
            for actor_id, sheet in sorted(ctx.check_sheets.items())
        ]
        if encounter_events is not None:
            # Combat beat: the ruleset's mechanical events ARE the state (no extraction). Wrap
            # them with ModeChanged in/out and the narrating BeatResolved, all one commit.
            cause = CausedBy(kind="player_action", participant_id=participant_id, beat_id=beat_id)
            # a fight played turn by turn opens in one beat and closes in another (D-112)
            opening = [
                mode_changed(
                    from_mode="freeroam", to_mode="encounter", cause=intent_text, caused_by=cause
                )
            ]
            closing = [
                mode_changed(
                    from_mode="encounter",
                    to_mode="freeroam",
                    cause="fight resolved",
                    caused_by=cause,
                )
            ]
            synopsis, scene = "", None
            if ctx.fight_ends and not self._bare:
                # D-133: the beat that ends a fight leaves the player in free play again, so the
                # one who reads the narration offers what to do next. Nothing else it reads is
                # kept: a fight's state is the ruleset's events alone.
                told = await self._extract(
                    campaign.branch_id,
                    await self._known_to_extractor(campaign.branch_id, intent_text, narration, ctx),
                    narration,
                    pc_actor_id=ctx.pc_actor_id,
                    lost=ctx.degraded,
                    fight=encounter_events,
                    fighters=_fighters(ctx, encounter_events),
                )
                ctx.suggestions = told.suggestions or ctx.suggestions
                synopsis, scene = told.synopsis, told.scene
            events: list[DomainEvent] = [
                *(opening if ctx.fight_opens else []),
                *check_events,  # before the fight, which started from these sheets
                *encounter_events,
                *(closing if ctx.fight_ends else []),
                beat_resolved(
                    beat_id=beat_id,
                    participant_id=participant_id,
                    intent_text=intent_text,
                    narration=narration,
                    pc_actor_id=ctx.pc_actor_id,
                    suggestions=ctx.suggestions,
                    degraded=ctx.degraded,
                    synopsis=synopsis,
                    scene=scene,
                ),
            ]
            extracted_n = 0
        else:
            # Free-roam: canonicalize prose through the extractor gauntlet. Bare mode records
            # only the transcript.
            told = (
                _Told()
                if self._bare
                else await self._extract(
                    campaign.branch_id,
                    await self._known_to_extractor(campaign.branch_id, intent_text, narration, ctx),
                    narration,
                    pc_actor_id=ctx.pc_actor_id,
                    lost=ctx.degraded,
                )
            )
            # D-128: what to do next is offered by the one who read the narration, when it offered
            # any; the planner's guesses, made before the turn was told, are only the fallback.
            ctx.suggestions = told.suggestions or ctx.suggestions
            events = [
                beat_resolved(
                    beat_id=beat_id,
                    participant_id=participant_id,
                    intent_text=intent_text,
                    narration=narration,
                    suggestions=ctx.suggestions,
                    threads=told.threads,
                    paced_thread=ctx.paced_thread.thread_id if ctx.paced_thread else "",
                    pc_actor_id=ctx.pc_actor_id,
                    # what the game asked to be told of, when a character was there to do it
                    cues=told.cues if ctx.pc_actor_id else [],
                    degraded=ctx.degraded,
                    synopsis=told.synopsis,
                    scene=told.scene,
                ),
                *check_events,
                *told.events,
            ]
            events += await self._moved_by_story(campaign, ctx, told.cues, ruleset_cause)
            extracted_n = len(told.events)
        return events, extracted_n, beat_id

    async def _moved_by_story(
        self, campaign: Campaign, ctx: _Context, cues: list[NoticedCue], cause: CausedBy
    ) -> list[DomainEvent]:
        """What the telling did to the acting character's sheet, by the ruleset's own reading of
        its cues (D-156), from the sheet this beat's checks left. Nothing without the hook, or
        for one in a fight, whose sheet the fight holds."""
        pc = ctx.pc_actor_id
        if self._ruleset is None or self._bare or not pc:
            return []
        if not callable(getattr(self._ruleset, "on_cues", None)):
            return []
        sheet = ctx.check_sheets.get(pc)
        if sheet is None:
            sheet = await self._store.get_sheet(campaign.branch_id, pc)
            ctx.sheets_read.setdefault(pc, sheet)
        for started, log in await self._store.open_encounters(campaign.branch_id):
            if pc in self._bound_to(started, log):
                return []
        new = after_cues(self._ruleset, sheet, cues)
        if new is None:
            return []
        return [sheet_updated(actor_id=pc, sheet=new, ruleset_id=self.ruleset_id, caused_by=cause)]

    async def _resolve_encounter(
        self, campaign: Campaign, ctx: _Context, trigger: PlanMechanic
    ) -> tuple[list[DomainEvent], list[str]] | None:
        """Build combatants from sheets (a default for an unsheeted combatant), auto-resolve the
        fight (docs/06, no LLM), and derive its consequences. Returns (events, traces), or None
        when no real fight forms — an attack with no distinct, known opponent falls back to
        free-roam rather than fabricating a won encounter against no one (review 3.3)."""
        assert self._ruleset is not None
        branch = campaign.branch_id
        # The acting participant's PC (OQ-7) — so P3's attack loots/injures on P3's PC, not the
        # campaign's first PC. Resolved once in _context, reused here.
        pc_id = ctx.pc_actor_id
        # ENTITY-RESOLVE the plan's refs (live-run finding, 2026-07-09): a small planner routinely
        # names the target ("Cass") instead of emitting its id ("a:cass"), which used to fall
        # through get_actor and silently drop the fight to free-roam. Resolve name→id (reusing the
        # extractor/Chronicler resolver) so "seize by force from Cass" actually forms the encounter.
        aggressor = await self._resolve_ref(branch, trigger.actor or pc_id)
        defender = await self._resolve_ref(branch, trigger.target)
        # D-127: an attack on someone the story showed but nobody tracks (a guard the narrator
        # never named) is still an attack on someone. The planner names them in a few words; one
        # by that name who is alive is that foe, else the fight makes them.
        # D-152: and it may be on several, the first of them the one attacked.
        said: dict[str, str] = {}  # how dangerous the plan calls those the world knows (D-163)
        foes, made = await self._foes(branch, trigger, defender, said) if aggressor else ([], {})
        foes = [f for f in foes if f != aggressor]
        defender = defender or next(iter(foes), "")
        # A real encounter needs two DISTINCT, KNOWN actors on OPPOSING sides. PC identity only
        # attributes consequences; it does not decide the split (so NPC-vs-NPC works too). An
        # unresolvable ref came back "" here → no fight forms (falls back to free-roam).
        if not aggressor or not defender or aggressor == defender:
            return None
        # No auto-resolved PvP (cross-phase review P7xP3): a party member's single beat must NOT
        # down + loot ANOTHER player's PC with no agency. If the target is another active PC, fall
        # back to free-roam (the clash is narrated, not mechanically auto-resolved). Consensual PvP
        # is future work behind the same seam.
        if await self._store.is_pc(branch, defender):
            return None
        # Nor may a beat send ANOTHER player's character into a fight (D-112 review): only the
        # acting player's own PC, or an NPC, can be the aggressor.
        if aggressor != pc_id and await self._store.is_pc(branch, aggressor):
            return None
        # A combatant already in a fight played turn by turn can't be pulled into another: the
        # open one would be hidden and never end (D-112 review). Falls back to free-roam.
        # Except to JOIN it (D-114): the acting player's character attacking someone in an open
        # fight enters that fight, on the side against them.
        # One who is, or was, in a fight still open starts or joins no other until it ends
        # (D-114 review): checked across EVERY open fight first, so the answer never depends on
        # the order they are listed in.
        fights = await self._store.open_encounters(branch)
        if any(aggressor in {c.actor_id for c in fighters_of(s, log)} for s, log in fights):
            return None
        for started, log in fights:
            if defender in {c.actor_id for c in fighters_of(started, log)}:
                return await self._join_fight(campaign, ctx, started, log, aggressor, defender)

        busy = {c.actor_id for s, log in fights for c in fighters_of(s, log)}
        allies = await self._allies(branch, ctx, trigger, busy | {aggressor, defender, *foes})
        more = [
            f
            for f in foes
            if f not in (aggressor, defender)
            and f not in busy
            and (f in made or not await self._store.is_pc(branch, f))
        ]
        setup: list[DomainEvent] = []
        combatants: list[Combatant] = []
        entering = [
            (aggressor, "aggressor"),
            *((a, "aggressor") for a in allies),
            (defender, "defender"),
            *((f, "defender") for f in more),
        ]
        entering, there, many = await self._sized_against(branch, ctx, entering, made, said)
        for actor_id, team in entering:
            facing = there["defender" if team == "aggressor" else "aggressor"]
            if (new := made.get(actor_id)) is not None:
                # not in the store until this beat commits: created and sheeted in its setup
                spec = CharSpec(
                    threat=new.threat, count=new.many, facing=facing, side=max(1, many[team])
                )
                sheet = build_character(self._ruleset, spec, Rng(0))
                setup += [
                    actor_created(
                        actor_id=actor_id,
                        name=new.name,
                        provenance=FOE_PROVENANCE,
                        threat=new.threat,
                    ),
                    sheet_updated(actor_id=actor_id, sheet=sheet, ruleset_id=self._ruleset.id),
                ]
                ctx.made_names[actor_id] = new.name
                combatants.append(Combatant(actor_id=actor_id, team=team, sheet=sheet))
                continue
            combatant = await self._combatant(
                branch,
                ctx,
                actor_id,
                team,
                setup,
                facing=facing,
                side=many[team],
                said=said.get(actor_id, ""),
            )
            if combatant is None:
                return None  # a ref that is not a known actor → not a real fight
            combatants.append(combatant)
        combatants = self._able(combatants, {aggressor, defender, *made})
        ctx.sides = await self._sides(branch, combatants, made)

        encounter_id = f"e:{new_id()}"
        rng = await self._beat_rng(campaign, preview=ctx.preview)
        if campaign.encounters == "turns" and any(c.is_pc for c in combatants):
            # D-112: the player picks their character's actions, one beat each
            step = open_fight(self._ruleset, combatants, rng, encounter_id=encounter_id)
            ctx.fight_opens = True
            events, traces = await self._fight_events(campaign, ctx, step, combatants)
            return [*setup, *events], traces
        enc_events, outcome = run_encounter(
            self._ruleset, combatants, rng, encounter_id=encounter_id
        )
        consequences = await self._combat_consequences(
            branch, outcome, combatants, made_names=ctx.made_names
        )

        names = {a.actor_id: a.name for a in await self._store.list_actors(branch)}
        names |= ctx.made_names
        traces = fight_lines(enc_events, names)
        # no winner: a mutual knockout (uro_pool's simultaneous rounds)
        traces.append(outcome_line(outcome.winner_team, combatants, names))
        return [*setup, *enc_events, *consequences], traces

    async def _sized_against(
        self,
        branch: str,
        ctx: _Context,
        entering: list[tuple[str, str]],
        made: dict[str, _MadeFoe],
        said: dict[str, str],
    ) -> tuple[list[tuple[str, str]], dict[str, list[dict[str, Any]]], dict[str, int]]:
        """What whoever gets their first sheet in this fight is told (D-163): the sheets on each
        side, and how many stand on it. Those already beaten are counted on neither, and come
        out of `entering`, whose first is the one attacking and whose first defender is the one
        attacked: those two stay. Someone known who has no sheet yet counts by the one their own
        spec gives them, unless a word of danger is what decides it: they are sized, not faced."""
        sheets: dict[str, dict[str, Any]] = {}
        for actor_id, _ in entering:
            if actor_id not in made and (
                known := ctx.check_sheets.get(actor_id)
                or await self._store.get_sheet(branch, actor_id)
            ):
                sheets[actor_id] = known
        sure = {entering[0][0], next(a for a, team in entering if team == "defender")}
        if set(sheets) - sure:  # only someone beside those two can be left out
            there_now = [
                Combatant(
                    actor_id=a,
                    team=team,
                    sheet=sheets[a],
                    is_pc=await self._store.is_pc(branch, a),
                    holdings=await self._holdings(branch, a),
                )
                for a, team in entering
                if a in sheets
            ]
            able = {c.actor_id for c in self._able(there_now, sure)}
            entering = [(a, team) for a, team in entering if a not in sheets or a in able]
        there: dict[str, list[dict[str, Any]]] = {"aggressor": [], "defender": []}
        many = dict.fromkeys(there, 0)
        for actor_id, team in entering:
            many[team] += made[actor_id].many if actor_id in made else 1
            if actor_id in sheets:
                there[team].append(sheets[actor_id])
        for actor_id, team in entering:
            if actor_id in made or actor_id in sheets:
                continue
            if await self._store.get_actor(branch, actor_id) is None:
                continue
            data, was = await self._store.actor_spec(branch, actor_id)
            if data or not await self._threat_said(was, said.get(actor_id, "")):
                there[team].append(await self._first_sheet(branch, actor_id))
        return entering, there, many

    async def _foes(
        self, branch: str, trigger: PlanMechanic, target: str, said: dict[str, str]
    ) -> tuple[list[str], dict[str, _MadeFoe]]:
        """Everyone an attack is on beside its resolved `target` (D-152), in the plan's order, and
        which of them it makes. An entry is someone ON STAGE by id, or words `_foe` reads. Several
        of one kind are one actor under a ruleset whose sheets stand for groups (`groups = True`),
        else an actor each. Passed over: the dead, a player's character, and an id nobody has,
        which is never made into a person. `said` is filled with the plan's word for each one the
        world already knows (D-163)."""
        listed = list(trigger.foes)
        key = canonical_name(trigger.foe)
        # several are listed whole, the one attacked among them, and may be told apart there only
        # by what they hold ("bruiser with a club" and two of "bruiser" are two)
        whole = sum(max(1, f.count) for f in listed) > 1
        names = [canonical_name(f.name) for f in listed]
        if (
            not target
            and key
            and key not in names
            and not (whole and any(same_kind(key, n) for n in names))
        ):
            listed.insert(0, PlanFoe(name=trigger.foe, threat=trigger.foe_threat))
        hit = await self._store.get_actor(branch, target) if target else None
        # the one attacked may be listed again in words: that is them, not another of them
        targets = {canonical_name(n) for n in (hit.name, *hit.aliases)} if hit else set()
        grouped = bool(getattr(self._ruleset, "groups", False))
        most = _MAX_SIDE if grouped else MAX_FOES
        ids: list[str] = []
        made: dict[str, _MadeFoe] = {}
        named: dict[str, int] = {}  # how many bear each name so far, so no two read the same
        kinds: dict[tuple[str, str], str] = {}  # a group already made, by name and threat
        for entry in listed:
            room = most - bool(target) - sum(made[i].many if i in made else 1 for i in ids)
            if room <= 0:
                break
            ref, count = entry.name, max(1, entry.count)
            actor = await self._store.get_actor(branch, ref)
            if actor is not None:
                fair = actor.status != "dead" and not await self._store.is_pc(branch, ref)
                if fair and ref != target and ref not in ids:
                    ids.append(ref)
                if fair and entry.threat:
                    said.setdefault(ref, entry.threat)
                continue
            if ref.startswith("a:"):
                continue
            key = canonical_name(ref)
            known, new = (target, None) if key in targets else await self._foe(branch, ref, "")
            if known and new is None:  # someone the world knows by those words is one of them
                if known != target:
                    if await self._store.is_pc(branch, known):
                        continue
                    if known not in ids:
                        ids.append(known)
                        room -= 1
                if entry.threat:
                    said.setdefault(known, entry.threat)
                named.setdefault(key, 1)
                count -= 1  # and the rest of them are others like them
            count = min(room, count)
            if count <= 0:
                continue
            _, new = await self._foe(branch, ref, entry.threat, another=True)
            if new is None:
                continue
            if grouped and (same := kinds.get((key, new.threat))):
                made[same] = made[same]._replace(many=made[same].many + count)
                continue
            for _ in range(1 if grouped else count):
                n = named[key] = named.get(key, 0) + 1
                foe = new._replace(
                    actor_id=f"a:{new_id()}",
                    name=new.name if n == 1 else f"{new.name} {n}",
                    many=count if grouped else 1,
                )
                ids.append(foe.actor_id)
                made[foe.actor_id] = foe
                kinds[key, new.threat] = foe.actor_id
        # a word said of `foe` is the target's only when they are one and the same
        foe_key = canonical_name(trigger.foe)
        meant = not foe_key or trigger.foe == target or any(same_kind(foe_key, n) for n in targets)
        if target and trigger.foe_threat and meant:
            said.setdefault(target, trigger.foe_threat)
        return ids, made

    async def _allies(
        self, branch: str, ctx: _Context, trigger: PlanMechanic, taken: set[str]
    ) -> list[str]:
        """Who the plan says fights beside the one attacking (D-152): known, alive, not away from
        the scene, in no fight, and never a player's character, who enters fights by its own
        player's word. Anyone else named is passed over: the fight goes on without them."""
        away = self._away(ctx.recall)
        out: list[str] = []
        for ref in trigger.allies:
            ally = await self._resolve_ref(branch, ref)
            if not ally or ally in taken or ally in out or ally in away:
                continue
            actor = await self._store.get_actor(branch, ally)
            if actor is None or actor.status == "dead" or await self._store.is_pc(branch, ally):
                continue
            out.append(ally)
        return out[: MAX_FOES - 1]

    def _able(self, combatants: list[Combatant], sure: set[str]) -> list[Combatant]:
        """Those who can fight at all, and whoever is `sure` to be in it: a friend, or another foe,
        already beaten isn't told as standing there with a blade. The ruleset says who stands."""
        assert self._ruleset is not None
        ctx = EncounterCtx(encounter_id="e:trial", combatants=copy.deepcopy(combatants))
        try:
            up = standing(self._ruleset, self._ruleset.start_encounter(ctx, Rng(0)))
        except Exception as exc:  # the fight itself will say what is wrong
            logger.warning("who can fight couldn't be read: %s", exc)
            return combatants
        return [c for c in combatants if up is None or c.actor_id in up or c.actor_id in sure]

    async def _sides(
        self, branch: str, combatants: list[Combatant], made: dict[str, _MadeFoe]
    ) -> str:
        """Who stands against whom, for the narrator: it was told of turns, and never of someone
        who had not had one yet."""
        sides: dict[str, list[str]] = {}
        for c in combatants:
            new = made.get(c.actor_id)
            actor = None if new else await self._store.get_actor(branch, c.actor_id)
            name = new.name if new else actor.name if actor else c.actor_id
            if new and new.many > 1:
                name = f"{name} ({new.many} of them)"
            # D-163: what sets them apart, unless the story has already shown them otherwise
            if self._ruleset is not None and (looks := looks_of(self._ruleset, c.sheet)):
                name = f"{name} [as the game has them: {looks}]"
            sides.setdefault(c.team, []).append(name)
        return " against ".join(", ".join(names) for names in sides.values())

    async def _foe(
        self, branch: str, words: str, threat: str, *, another: bool = False
    ) -> tuple[str, _MadeFoe | None]:
        """Who an attack with no resolvable target is on (D-127): the planner's few words for
        someone the story showed. A living person the world knows by those words is who is meant,
        and so is a foe an open fight made by them; otherwise one is made (provenance `foe`),
        unless the instance bars play from making people. ("", None) when the words name nobody.
        `another`: one is made even so, for the second and third of a kind."""
        assert self._ruleset is not None
        name = " ".join(words.split())[:_FOE_CHARS].strip()
        # words a model writes when it has nobody to name ("none", "n/a", "..."), or an article
        # alone, name nobody
        key = canonical_name(name)
        if not key or key in ("the", "a", "an") or is_placeholder(name):
            return "", None
        rows = (await self._store.query_across([branch], ["actors"]))[branch]["actors"]
        same = [
            r
            for r in rows
            if not another
            and r["status"] != "dead"
            and key in {canonical_name(r["name"]), *(canonical_name(a) for a in r["aliases"])}
        ]
        # A person the world already knows by those words is who is meant. A foe an earlier fight
        # made is that foe only while its fight is still open (the attack then joins it): a guard
        # beaten yesterday is not the guard at today's gate.
        person = next((r for r in same if r["provenance"] != FOE_PROVENANCE), None)
        if person is not None:
            return str(person["actor_id"]), None
        fighting = {
            c.actor_id
            for started, log in await self._store.open_encounters(branch)
            for c in fighters_of(started, log)
        }
        still = next((r for r in same if r["actor_id"] in fighting), None)
        if still is not None:
            return str(still["actor_id"]), None
        if not (await self._store.get_extraction_policy()).extract_actors:
            return "", None
        scale = threat_scale(self._ruleset)
        threat = read_threat(threat, scale.words, scale.kinds) if scale is not None else ""
        actor_id = f"a:{new_id()}"
        return actor_id, _MadeFoe(actor_id, name, threat)

    async def _combatant(
        self,
        branch: str,
        ctx: _Context,
        actor_id: str,
        team: str,
        setup: list[DomainEvent],
        *,
        facing: list[dict[str, Any]] | None = None,
        side: int = 1,
        said: str = "",
    ) -> Combatant | None:
        """`actor_id` as it enters a fight on `team`, or None for an unknown actor. An unsheeted
        one gets a first sheet from its spec (D-112), whose SheetUpdated is added to `setup`.
        `said`: how dangerous the plan calls them, noted beside what the story showed (D-163)."""
        assert self._ruleset is not None
        if await self._store.get_actor(branch, actor_id) is None:
            return None
        # a check earlier in this beat may have changed it (a push's strain): fight from that
        sheet_dict = ctx.check_sheets.get(actor_id)
        if sheet_dict is None:
            sheet_dict = await self._store.get_sheet(branch, actor_id)
            ctx.sheets_read.setdefault(actor_id, sheet_dict)
        if sheet_dict is None:  # a known-but-unsheeted combatant: built from its spec (D-112)
            # (not the one a check earlier in this beat rolled on, which knew nothing of who else is
            # in the fight: alone against the player's character, the two come out the same)
            _, was = await self._store.actor_spec(branch, actor_id)
            threat = await self._threat_said(was, said)
            if threat != was:
                setup.append(actor_threat_noted(actor_id=actor_id, threat=threat))
            sheet_dict = await self._first_sheet(branch, actor_id, facing, side, threat)
            setup.append(
                sheet_updated(actor_id=actor_id, sheet=sheet_dict, ruleset_id=self._ruleset.id)
            )
        return Combatant(
            actor_id=actor_id,
            team=team,
            sheet=sheet_dict,
            is_pc=await self._store.is_pc(branch, actor_id),
            holdings=await self._holdings(branch, actor_id),
        )

    async def _threat_said(self, was: str, said: str) -> str:
        """What is noted of a known person once a plan calls them `said` (D-163): the same rule as
        for what the narration shows, and nothing new where play may not add to people."""
        scale = threat_scale(self._ruleset)
        new = read_threat(said, scale.words, scale.kinds) if scale is not None else ""
        if scale is None or not new:
            return was
        if not (await self._store.get_extraction_policy()).extract_actors:
            return was
        return join_threat(scale, was, new)

    async def _join_fight(
        self,
        campaign: Campaign,
        ctx: _Context,
        started: dict[str, Any],
        log: list[dict[str, Any]],
        joiner: str,
        foe: str,
    ) -> tuple[list[DomainEvent], list[str]] | None:
        """The acting player's character enters an open fight by attacking someone in it (D-114),
        on the side against them. None (the beat plays as free-roam) when it can't: the joiner
        isn't the acting player's own character or couldn't stand in the fight, the fight isn't
        one of this campaign's own turn-by-turn fights, the foe has already left it or has a
        player character on its side (no PvP), the fight is another ruleset's, or the ruleset
        takes no one into a fight under way."""
        assert self._ruleset is not None
        branch = campaign.branch_id
        rid = started.get("ruleset_id")
        if not ctx.pc_actor_id or joiner != ctx.pc_actor_id or (rid and rid != self._ruleset.id):
            return None
        fighters = fighters_of(started, log)
        # Only a campaign that plays its fights turn by turn, and only the fight of one of its
        # own characters (D-114 review): another campaign on the same branch may play other
        # settings, and the fight replays under the ones it began with.
        ours = set(await self._store.campaign_pcs(campaign.campaign_id))
        if campaign.encounters != "turns" or not any(c.actor_id in ours for c in fighters):
            return None
        foe_team = next(c.team for c in fighters if c.actor_id == foe)
        against = sorted({c.team for c in fighters} - {foe_team})
        if len(against) != 1 or any(c.is_pc for c in fighters if c.team == foe_team):
            return None
        state, _, _ = replay_fight(self._ruleset, started, log)
        now = standing(self._ruleset, state)
        if now is not None and foe not in now:
            return None
        setup: list[DomainEvent] = []
        combatant = await self._combatant(branch, ctx, joiner, against[0], setup)
        if combatant is None or not combatant.is_pc:
            return None
        step = join_fight(self._ruleset, started, log, combatant)
        if step is None:
            return None
        # commits only if the fight still has the log this join was played from
        ctx.fight, ctx.fight_opens = (started, log), False
        events, traces = await self._fight_events(campaign, ctx, step, [*fighters, combatant])
        name = (await self._store.get_actor(branch, joiner)).name  # type: ignore[union-attr]
        # the joiner is the acting player's own character: said so, or the narrator has told them
        # as a stranger arriving beside "you" (live, 2026-11-22)
        return [*setup, *events], [
            f'{name} (the player\'s own character, "you") joins the fight',
            *traces,
        ]

    async def _combat_consequences(
        self,
        branch_id: str,
        outcome: EncounterOutcome,
        combatants: list[Combatant],
        released: frozenset[str] = frozenset(),
        made_names: dict[str, str] | None = None,
    ) -> list[DomainEvent]:
        """Persistent fallout of a decided fight: each combatant on the losing team is wounded
        (a truth=true claim) and the victor loots their items (ItemTransferred). Emitted by P.
        A MUTUAL knockout (no winner — reachable with simultaneous rounds) still wounds everyone
        who went down, but nobody loots. The victor is the first on the winning side still
        standing at the end (D-114 review: never one who fled or was beaten); with none, nobody
        loots. `released` are player characters who left before the deciding beat: beaten ones
        are still wounded, but what they hold is theirs (it may be from after the fight)."""
        if outcome.winner_team is None:
            losers, victor = list(outcome.out_of_fight), None
        else:
            still = set(outcome.survivors) - set(outcome.fled)
            victors = [
                c.actor_id
                for c in combatants
                if c.team == outcome.winner_team and c.actor_id in still
            ]
            # one who got away (D-114) is neither wounded nor looted: they left before the end
            losers = [
                c.actor_id
                for c in combatants
                if c.team != outcome.winner_team and c.actor_id not in outcome.fled
            ]
            if not losers:
                return []
            victor = victors[0] if victors else None
        cause = CausedBy(kind="player_action")
        events: list[DomainEvent] = []
        for loser in losers:
            # Use the display name in the claim's prose (recall feeds it to the narrator); keep
            # the actor id only in subject_refs, never leak a raw a:… id into narration.
            actor = await self._store.get_actor(branch_id, loser)
            # a foe this beat made (D-127) is not in the store until the beat commits
            name = actor.name if actor is not None else (made_names or {}).get(loser, loser)
            events.append(
                claim_recorded(
                    claim_id=f"c:{new_id()}",
                    statement=f"{name} was beaten down in the brawl and left wounded.",
                    subject_refs=[loser],
                    truth="true",
                    origin="mechanics",
                    caused_by=cause,
                )
            )
            if victor is None or loser in released:
                continue  # nobody left standing to loot, or the loser left before the end
            for item_id in await self._store.items_owned_by(branch_id, loser):
                events.append(
                    item_transferred(
                        item_id=item_id,
                        from_ref=loser,
                        to_ref=victor,
                        means="looted",
                        caused_by=cause,
                    )
                )
        return events

    async def _plan(
        self, campaign: Campaign, intent_text: str, recall: RecallBundle, pc_actor_id: str
    ) -> BeatPlan:
        """Planner [2] + deterministic plan validation. The only replanning point (docs/13):
        up to 2 re-asks with the validation error attached; exhausting them fails the beat."""
        assert self._ruleset is not None
        affordances = self._ruleset.affordances()
        known_ids = {a.actor_id for a in recall.actors} | ({pc_actor_id} if pc_actor_id else set())
        _, env = await self._prompt_style(campaign.branch_id)
        scale = threat_scale(self._ruleset)
        messages = build_planner_messages(
            affordances,
            recall,
            pc_actor_id,
            intent_text,
            env=env,
            threat_words=scale.words if scale else (),
            threat_kinds=scale.kinds if scale else (),
        )
        reason = "no plan produced"
        for _ in range(3):  # 1 attempt + 2 re-asks (docs/13)
            raw = await self._router.complete(
                "planner",
                messages,
                json_mode=True,
                json_schema=_PLAN_SCHEMA,
                temperature=0.2,
                max_tokens=1024,
                branch_id=campaign.branch_id,
                recorder=self._recorder,
            )
            plan = parse_plan(raw)
            if plan is None:
                reason = "output was not a valid BeatPlan JSON object"
            else:
                errors = validate_plan(plan, affordances, known_ids)
                if not errors:
                    return plan
                reason = "; ".join(errors)
            messages = [
                *messages,
                Message(
                    role="user",
                    content=f"That plan was invalid ({reason}). Return a corrected JSON BeatPlan.",
                ),
            ]
        raise PlannerError(f"planner failed after re-asks: {reason}")

    async def _mechanics(
        self,
        campaign: Campaign,
        plan: BeatPlan,
        recall: RecallBundle,
        pc_actor_id: str,
        modifiers: dict[str, Any] | None = None,
        *,
        preview: bool = False,
    ) -> MechanicsResult:
        """Mechanics gate [3]: resolve the plan's free-roam checks via the ruleset. No LLM."""
        assert self._ruleset is not None
        branch = campaign.branch_id
        actor_ids = {pc_actor_id} if pc_actor_id else set()
        actor_ids |= {m.actor for m in plan.mechanics if m.actor}
        reach, aims = await self._reach(campaign, plan, recall, pc_actor_id)
        near = {a for ids in reach.values() for a in ids}
        sheets: dict[str, dict[str, Any]] = {}
        read: dict[str, dict[str, Any] | None] = {}
        passive: set[str] = set()
        for aid in sorted(actor_ids | near):
            if aid != pc_actor_id and await self._store.is_pc(campaign.branch_id, aid):
                passive.add(aid)
            if aid in passive and aid not in near:
                # Another player's PC rolls in THEIR beats, never in this one (P7 x D-61 review,
                # the same rule as the fight path's PvP guard): left unsheeted, the gate skips it.
                logger.info("check on %r skipped: it is another participant's PC", aid)
                continue
            sheet = read[aid] = await self._store.get_sheet(campaign.branch_id, aid)
            if (
                sheet is None
                and aid != pc_actor_id
                and await self._store.get_actor(campaign.branch_id, aid) is not None
            ):
                # A known NPC's check rolls on a first sheet (D-114) built from the spec and
                # danger word it carries. For the roll only: it is not committed (see _beat_events).
                # Sized up against the player's character alone (D-163); a fight that follows
                # builds its own, knowing everyone in it.
                met = await self._store.get_sheet(campaign.branch_id, pc_actor_id)
                sheet = await self._first_sheet(campaign.branch_id, aid, [met] if met else None)
            if sheet is not None:
                sheets[aid] = sheet
        if pc_actor_id and pc_actor_id not in sheets:
            # A ruleset-bound beat whose PC has no sheet resolves 0 checks — surface it rather
            # than silently skip. (world new / campaign new sheet the PC; this is an edge.)
            logger.warning("ruleset-bound beat: PC %r has no sheet; checks skipped", pc_actor_id)
        held = {aid: await self._holdings(campaign.branch_id, aid) for aid in sheets}
        rng = await self._beat_rng(campaign, preview=preview)
        gate = resolve_mechanics(
            self._ruleset,
            plan,
            sheets,
            pc_actor_id,
            rng,
            holdings=held,
            modifiers=modifiers,
            reach=reach,
            aims=aims,
            passive=passive,
        )
        if near:  # the ruleset knows people by id; whoever reads its words knows them by name
            names = {a: v.name for a in near if (v := await self._store.get_actor(branch, a))}
            for check in gate.resolved:
                check.result.trace = by_name(check.result.trace, names)
        # Only the ACTING PC's sheet takes a check's consequences (strain, XP). An NPC's check rolls
        # and is reported (CheckResolved), but costs and advancement are a player character's, as
        # in a fight (D-63).
        # Someone that PC helped is the other exception (D-154).
        kept = {pc_actor_id, *gate.helped}
        gate.sheets = {k: v for k, v in gate.sheets.items() if k in kept}
        gate.read = read
        return gate

    async def _reach(
        self, campaign: Campaign, plan: BeatPlan, recall: RecallBundle, pc_actor_id: str
    ) -> tuple[dict[int, list[str]], dict[int, str]]:
        """Whom each of the acting character's own checks may reach (D-154), by its place in the
        plan: its target, then any `allies` it names. Only who can be helped now: known, alive, not
        away from the scene, and in no fight, which holds the sheets of those in it. And who each
        is for (D-160), reachable or not: themself, someone, or the plan's words for them."""
        assert self._ruleset is not None
        branch = campaign.branch_id
        fights = {a.id for a in self._ruleset.affordances() if a.starts_encounter}
        asked = {
            i: [r for r in (m.target, *m.allies) if r]
            for i, m in enumerate(plan.mechanics)
            if m.affordance not in fights and m.actor in ("", pc_actor_id)
        }
        if not pc_actor_id or not any(asked.values()):
            return {}, {}
        held = {
            a
            for s, log in await self._store.open_encounters(branch)
            for a in self._bound_to(s, log)
        }
        away = self._away(recall)
        out: dict[int, list[str]] = {}
        aims: dict[int, str] = {}
        for i, refs in asked.items():
            for ref in refs[:MAX_FOES]:
                me = ref.strip().casefold() in _MYSELF
                who = pc_actor_id if me else await self._resolve_ref(branch, ref)
                aims.setdefault(i, who or ref)
                if not who or who == pc_actor_id or who in held | away or who in out.get(i, []):
                    continue
                # someone this turn's words didn't recall at all is there only if the last turn left
                # them there; a player's character is at the table
                if (
                    recall.scene is not None
                    and who not in {a.actor_id for a in recall.actors}
                    and who not in recall.scene.present
                    and not await self._store.is_pc(branch, who)
                ):
                    continue
                actor = await self._store.get_actor(branch, who)
                if actor is not None and actor.status != "dead":
                    out.setdefault(i, []).append(who)
        return out, aims

    @staticmethod
    def _away(recall: RecallBundle) -> set[str]:
        """Those the scene says are only spoken of (D-145); nobody, when it wasn't recorded."""
        if recall.scene is None:
            return set()
        return {a.actor_id for a in scene_split(recall.scene, recall.actors)[1]}

    async def _holdings(self, branch_id: str, actor_id: str) -> list[Holding]:
        """What an actor holds, as a check or a fight sees it (D-112)."""
        return [Holding(**h) for h in await self._store.holdings(branch_id, actor_id)]

    async def _first_sheet(
        self,
        branch_id: str,
        actor_id: str,
        facing: list[dict[str, Any]] | None = None,
        side: int = 1,
        threat: str | None = None,
    ) -> dict[str, Any]:
        """The sheet an unsheeted actor gets the first time one is needed (D-112): built by the
        ruleset from the spec and threat word the actor carries (`threat` in its place, when this
        beat notes another), else its default. A spec the
        world's ruleset can't build (a pack written for another game) falls back to the default,
        logged, rather than failing the beat."""
        assert self._ruleset is not None
        data, noted = await self._store.actor_spec(branch_id, actor_id)
        threat = noted if threat is None else threat
        hint = CharSpec(threat=threat, facing=facing or [], side=max(1, side))
        try:
            return build_character(self._ruleset, hint.model_copy(update={"data": data}), Rng(0))
        except CharSpecError as exc:
            logger.warning("actor %r: its spec doesn't build (%s); its hint alone", actor_id, exc)
            return build_character(self._ruleset, hint, Rng(0))

    async def _beat_rng(self, campaign: Campaign, *, preview: bool = False) -> Rng:
        """A per-beat seeded Rng from the campaign SEED + the commit DEPTH it builds on (G-3).

        The RNG STREAM is now a pure function of (seed, depth): the seed is fixed at campaign
        creation (persisted) and depth is the generation count from genesis — no random per-run id.
        (Before G-3 this hashed campaign_id:head_commit, both freshly `new_id()` per run, so even a
        REPLAY of the same log rolled different dice and a guaranteed-loss fight would occasionally
        flip — a flaky gate.) Honest scope: this fixes the RNG stream, not the whole outcome — the
        outcome also depends on the sheets/combatants the beat feeds the ruleset. So a fight replays
        identically GIVEN an identical event log up to it; that holds under a deterministic provider
        (the stub — which is what makes the CI gate reproducible, G-3's actual target) or on replay,
        but NOT necessarily across live-LLM runs, where the log (hence depth, hence whether/where a
        fight even triggers) can itself vary."""
        branch = await self._store.get_branch(campaign.branch_id)
        depth = branch.head_depth if branch else 0
        # a dry-run never shows the dice the real beat will roll (D-140)
        stream = f"{campaign.seed}:{depth}:preview" if preview else f"{campaign.seed}:{depth}"
        digest = hashlib.sha256(stream.encode()).hexdigest()
        return Rng(int(digest[:12], 16))

    async def _remember(
        self,
        branch_id: str,
        commit_id: str,
        text: str,
        entity_refs: list[str],
        *,
        intent: str = "",
    ) -> None:
        """Embed the beat (its intent with its narration, D-75) and index it for later semantic
        recall; the narration alone is what recall later shows.

        Post-commit and fully best-effort: the beat is ALREADY committed, so nothing
        here — a failed embed, an empty vector, or a memory-write DB error — may raise
        out and fail a beat that persisted. The memory index is a rebuildable aux cache.
        """
        embed_text = memory_embed_text(intent, text)
        try:
            vectors = await self._router.embed(
                "embedder", [embed_text], branch_id=branch_id, recorder=self._recorder
            )
            vector = vectors[0] if vectors else None
            if not vector or not any(vector):  # empty/zero-norm → nothing worth indexing
                return
            await self._store.add_memory(
                branch_id=branch_id,
                commit_id=commit_id,
                kind="beat",
                text=text,
                vector=vector,
                entity_refs=entity_refs,
                embed_text=embed_text,
            )
        except Exception as exc:  # never fail a committed beat
            logger.warning("memory write failed for a committed beat: %s", exc)

    async def _known_to_extractor(
        self, branch_id: str, intent_text: str, narration: str, ctx: _Context
    ) -> RecallBundle:
        """What the extractor is shown as KNOWN (D-82): recall over the intent AND this beat's
        narration. The beat's recall was built from the intent before the prose existed, so when a
        narration brought back someone the intent hadn't named (a callback, mostly), none of their
        facts were KNOWN and the extractor recorded them again in new words — 14 restatements over
        60 callback narrations in a replay, 2 with this. Falls back to the beat's recall if the
        read fails."""
        try:
            return await assemble_recall(
                self._store,
                branch_id,
                f"{intent_text}\n{narration}",
                self._recency,
                pc_actor_id=ctx.pc_actor_id,
            )
        except Exception as exc:
            logger.warning("couldn't widen the extractor's known state: %s", exc)
            return ctx.recall

    async def _extract(
        self,
        branch_id: str,
        recall: RecallBundle,
        narration: str,
        *,
        pc_actor_id: str = "",
        lost: list[str] | None = None,
        fight: list[DomainEvent] | None = None,
        fighters: frozenset[str] = frozenset(),
    ) -> _Told:
        """Extract state from prose through the gauntlet. Up to 2 re-asks on unparseable
        output (docs/13, mirroring the planner); exhausting them → narration-only beat (state
        integrity is never sacrificed to keep prose, and prose is never lost to keep state).
        Also returns the live threads the beat brought into play (D-95) and the bound ruleset's
        cues the narration showed (D-122), both for its BeatResolved, and what the player might
        do next given what was just told (D-128). Names itself in `lost` when nothing could be
        extracted (D-143). A beat that ends a fight gives the `fight`'s events and who was in it:
        it keeps those and none found here, so its scene may only name who they made."""
        _, env = await self._prompt_style(branch_id)
        # the bound ruleset's own threat scale (D-116); without a ruleset, the one this engine
        # was given (a campaign played without mechanics), else none
        scale = threat_scale(self._ruleset) if self._ruleset is not None else self._threat
        declared = cues_of(self._ruleset) if self._ruleset is not None else []
        messages = build_extractor_messages(recall, narration, env=env, threat=scale, cues=declared)
        raw = ""
        for _ in range(3):  # 1 attempt + 2 re-asks (docs/13)
            try:
                # Generous cap: extraction JSON can be dense; a truncated response parses to
                # nothing and silently drops state (worse than a slow beat). The router meters
                # each attempt and stores its full response (D-66).
                raw = await self._router.complete(
                    "extractor",
                    messages,
                    json_mode=True,
                    json_schema=_EXTRACTION_SCHEMA,
                    temperature=0.1,
                    max_tokens=4096,
                    branch_id=branch_id,
                    recorder=self._recorder,
                )
            except ProviderError as exc:
                # The router has already tried again (D-143) — bail to narration-only, and say so.
                logger.warning("extractor call failed; committing narration-only beat: %s", exc)
                if lost is not None:
                    lost.append("extraction")
                return _Told()
            extraction = parse_extraction(raw)
            if extraction is not None:
                policy = await self._store.get_extraction_policy()
                events = await run_gauntlet(
                    self._store,
                    branch_id,
                    extraction,
                    policy=policy,
                    narration=narration,
                    threat_words=scale.words if scale else (),
                    threat_kinds=scale.kinds if scale else (),
                )
                touched = touched_threads(extraction, recall.active_threads, events)
                return _Told(
                    events=events,
                    threads=touched,
                    cues=noticed_cues(extraction, declared),
                    suggestions=offered_suggestions(extraction),
                    synopsis=synopsis_of(extraction),
                    scene=await scene_told(
                        self._store,
                        branch_id,
                        extraction,
                        events if fight is None else fight,
                        pc_actor_id,
                        recall=recall,
                        fighters=fighters,
                    ),
                )
            messages = [
                *messages,
                Message(
                    role="user",
                    content="That was not a parseable JSON object matching the schema. "
                    "Return ONLY the corrected JSON object, nothing else.",
                ),
            ]
        # Log an excerpt of the last response; every attempt's full response is in llm_calls too
        # (D-66: `uro calls --stage extractor`), so a lost beat can be diagnosed after the fact.
        logger.warning(
            "extractor output not parseable after re-asks; committing narration-only beat. "
            "Last response (first %d chars): %r",
            _EXCERPT,
            raw[:_EXCERPT],
        )
        if lost is not None:
            lost.append("extraction")
        return _Told()
