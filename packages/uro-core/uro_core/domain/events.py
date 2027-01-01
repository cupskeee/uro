"""Domain events — the source of truth (docs/03, 12).

Phase 0 carries only the two event types the walking skeleton needs: `WorldGenesis`
and `BeatResolved`. The envelope matches docs/12; more payload types arrive with the
event catalog in later phases.
"""

from __future__ import annotations

from typing import Any, Literal, get_args

from pydantic import BaseModel, ConfigDict, Field, model_validator

from uro_core.domain.ids import new_id

Segment = Literal["morning", "afternoon", "evening", "night"]
CausedByKind = Literal[
    "player_action", "agenda", "history", "ruleset", "system", "external", "module"
]
Truth = Literal["true", "false", "unknown"]  # engine-level ground truth of a claim (docs/02)


class WorldTime(BaseModel):
    """In-fiction time: absolute day since epoch + segment (docs/12, D-22)."""

    day: int = 0
    segment: Segment = "morning"


HistoryPass = Literal["seeding", "adaptation", "backfill", "timeskip"]


class CausedBy(BaseModel):
    """Provenance of an event (docs/12). The `history` kind carries a `pass`
    discriminator (seeding|adaptation|backfill|timeskip) — serialized under the wire
    key `pass` (a Python keyword, so the field is `history_pass` with that alias)."""

    model_config = ConfigDict(populate_by_name=True)

    kind: CausedByKind
    participant_id: str | None = None
    beat_id: str | None = None
    history_pass: HistoryPass | None = Field(default=None, alias="pass")
    encounter_id: str | None = None  # ruleset kind: which encounter produced the effect
    rule_id: str | None = None  # module kind: which reaction-layer rule emitted this (docs/17)


class DomainEvent(BaseModel):
    """One typed, append-only fact. `payload` is validated per type by helpers below."""

    event_id: str = Field(default_factory=new_id)
    event_type: str
    entity_refs: list[str] = Field(default_factory=list)
    world_time: WorldTime = Field(default_factory=WorldTime)
    caused_by: CausedBy
    payload: dict[str, Any]


# --- Payload models (validated shapes; stored as the envelope's `payload` dict) ---


class WorldGenesisPayload(BaseModel):
    v: int = 1
    world_name: str
    tone: list[str] = Field(default_factory=list)  # narrator style tags from the pack (docs/09)
    prompt_overrides: dict[str, str] = Field(default_factory=dict)  # pack prompts/ (filename→j2)
    ruleset_id: str = ""  # the pack's declared ruleset (docs/06); "" → the default (uro-basic)
    ruleset_version: str = ""
    # The pack's `[ruleset.config]` (D-62): the game's settings for its ruleset, inline like the
    # rule pack — immutable, so every campaign and fork of the world plays the same rules.
    ruleset_config: dict[str, Any] = Field(default_factory=dict)
    # The Reaction-Layer rule pack, carried INLINE (docs/17) — like prompt_overrides — so an
    # exported world stays self-contained: reactions still fire after import on a host lacking the
    # pack files. {} = no rule pack. Serialized RulePack (rules_api_version + rules + agendas).
    rule_pack: dict[str, Any] = Field(default_factory=dict)
    # The pack's `[clock]` settings (D-80): which of the engine's policies move the world's day.
    # {} = the defaults (an intent that passes days moves it, D-77).
    clock: dict[str, Any] = Field(default_factory=dict)
    # The pack's `[pacing]` settings (D-95): when the engine names a quiet plot to the narrator.
    # {} = the defaults (`pipeline/pacing.py`).
    pacing: dict[str, Any] = Field(default_factory=dict)
    # A fresh PC's starting gear in this world (D-97): item names, the game's own, or
    # `{name, data}` with opaque data a ruleset may read (D-112). [] = none.
    # D-113: the player characters the world's author suggests — offers, not actors: each
    # {id, name, line, portrait, spec, provenance}; nothing exists until a campaign begins as one
    characters: list[dict[str, Any]] = Field(default_factory=list)
    starting_gear: list[str | dict[str, Any]] = Field(default_factory=list)
    # What a platform lists the world by (D-104): the pack's pitch and its `[content]` declaration
    # ({} = none declared), and the whole parsed manifest, so a later step that reads the manifest
    # (History seeding) works from the world alone. {} for a world made without a pack.
    description: str = ""
    content: dict[str, Any] = Field(default_factory=dict)
    manifest: dict[str, Any] = Field(default_factory=dict)


class NoticedCue(BaseModel):
    """A cue the beat's narration showed (D-122): the ruleset's own key, what it was about in a
    few of the prose's words ("the brass key"; "" when about nothing in particular), and a count
    only when the prose stated one. A report and nothing more: no projection reads it."""

    key: str
    text: str = ""
    count: int | None = None


class SceneTold(BaseModel):
    """Where a beat's narration left the scene (D-145): the place, and who is there with the acting
    character. Said by whoever read the narration, not worked out from whose name came up."""

    place_id: str = ""  # a place the world knows, "" when the narration named none
    place: str = ""  # as told
    present: list[str] = Field(default_factory=list)  # actor ids
    others: list[str] = Field(default_factory=list)  # people there with no name ("the ferryman")


class BeatResolvedPayload(BaseModel):
    v: int = 1
    beat_id: str
    participant_id: str
    intent_text: str
    narration: str
    # one sentence of what happened (D-146), what the narrator is told of beats past its window
    synopsis: str = ""
    # The live threads this beat brought into play (D-95): the KNOWN threads the extractor says
    # the narration developed, plus any it created or resolved. What the pacing director reads.
    threads: list[str] = Field(default_factory=list)
    # The quiet thread the engine named to the narrator on this beat (D-95), "" if none.
    paced_thread: str = ""
    # The character the participant played the beat as (D-115), "" when none or not recorded:
    # whose dice a saved check's player view is.
    pc_actor_id: str = ""
    # The ruleset's cues this beat's narration showed happening to that character (D-122).
    cues: list[NoticedCue] = Field(default_factory=list)
    # What the player might do next, as offered with this beat (D-128): kept so a reload has them.
    suggestions: list[str] = Field(default_factory=list)
    # What the beat went without because a model call failed (D-143): `extraction`, `recall`.
    degraded: list[str] = Field(default_factory=list)
    scene: SceneTold | None = None  # None: not recorded (a fight's turn, an older beat)


# --- Constructors (the only sanctioned way to mint these events) ---


def world_genesis(
    world_name: str,
    *,
    tone: list[str] | None = None,
    prompt_overrides: dict[str, str] | None = None,
    ruleset_id: str = "",
    ruleset_version: str = "",
    ruleset_config: dict[str, Any] | None = None,
    rule_pack: dict[str, Any] | None = None,
    clock: dict[str, Any] | None = None,
    pacing: dict[str, Any] | None = None,
    starting_gear: list[str | dict[str, Any]] | None = None,
    description: str = "",
    content: dict[str, Any] | None = None,
    manifest: dict[str, Any] | None = None,
    characters: list[dict[str, Any]] | None = None,
) -> DomainEvent:
    return DomainEvent(
        event_type="WorldGenesis",
        caused_by=CausedBy(kind="system"),
        payload=WorldGenesisPayload(
            world_name=world_name,
            tone=tone or [],
            prompt_overrides=prompt_overrides or {},
            ruleset_id=ruleset_id,
            ruleset_version=ruleset_version,
            ruleset_config=ruleset_config or {},
            rule_pack=rule_pack or {},
            clock=clock or {},
            pacing=pacing or {},
            starting_gear=starting_gear or [],
            description=description,
            content=content or {},
            manifest=manifest or {},
            characters=characters or [],
        ).model_dump(),
    )


def beat_resolved(
    *,
    beat_id: str,
    participant_id: str,
    intent_text: str,
    narration: str,
    synopsis: str = "",
    threads: list[str] | None = None,
    paced_thread: str = "",
    pc_actor_id: str = "",
    cues: list[NoticedCue] | None = None,
    suggestions: list[str] | None = None,
    degraded: list[str] | None = None,
    scene: SceneTold | None = None,
) -> DomainEvent:
    return DomainEvent(
        event_type="BeatResolved",
        caused_by=CausedBy(kind="player_action", participant_id=participant_id, beat_id=beat_id),
        payload=BeatResolvedPayload(
            beat_id=beat_id,
            participant_id=participant_id,
            intent_text=intent_text,
            narration=narration,
            synopsis=synopsis,
            threads=threads or [],
            paced_thread=paced_thread,
            pc_actor_id=pc_actor_id,
            cues=cues or [],
            suggestions=suggestions or [],
            degraded=degraded or [],
            scene=scene,
        ).model_dump(),
    )


# --- Epistemic layer: actors, claims, beliefs (docs/02, 12) ---
#
# Phase 1 subset of the catalog. These are the events the extractor proposes and
# that drive the projections structured recall reads back. `_default_cause` keeps
# constructors ergonomic while letting the pipeline pass a real player_action cause.


def _default_cause(caused_by: CausedBy | None) -> CausedBy:
    return caused_by or CausedBy(kind="system")


def module_cause(rule_id: str) -> CausedBy:
    """Provenance for a Reaction-Layer emission (docs/17, D-33). `kind="module"` keeps
    pack-authored reactions auditable and stops them laundering as trusted agenda/history."""
    return CausedBy(kind="module", rule_id=rule_id)


class ActorCreatedPayload(BaseModel):
    v: int = 1
    actor_id: str
    name: str
    tier: int = Field(default=1, ge=0, le=3)  # T0 extra … T3 agent (docs/02)
    role: str = ""
    aliases: list[str] = Field(default_factory=list)
    provenance: str = ""  # D-108: "author" or "ai_backfill" (a pack); "" = not recorded
    # D-112: what the ruleset builds this actor's sheet from, the first time one is needed: a
    # pack's opaque spec, and one word of the ruleset's own threat scale (D-116,
    # rulesets.base.ThreatScale).
    spec: dict[str, Any] = Field(default_factory=dict)
    threat: str = ""


class ActorRenamedPayload(BaseModel):
    """A character's name changed (D-112): only while its build is still open (before the story
    has used it), so the record never narrates one name and shows another for the same past."""

    v: int = 1
    actor_id: str
    name: str


class ActorThreatNotedPayload(BaseModel):
    """The danger word for an actor who had none (D-112's live pass): people are usually named
    before they are described, so the first word the narration shows for a known, untagged person
    is recorded. The first one stands, and a word may later join a kind, or a kind a word, whole
    in `threat` (D-163: "ogre", then "deadly ogre"). It is only what the
    actor's first sheet is built from."""

    v: int = 1
    actor_id: str
    threat: str


class ActorPromotedPayload(BaseModel):
    v: int = 1
    actor_id: str
    from_tier: int = Field(ge=0, le=3)
    to_tier: int = Field(ge=0, le=3)
    reason: str


class ClaimRecordedPayload(BaseModel):
    v: int = 1
    claim_id: str
    statement: str
    subject_refs: list[str] = Field(default_factory=list)
    truth: Truth = "unknown"
    origin: str = ""  # what produced it (event/actor ref, or "narration")
    created_day: int = 0  # in-fiction birth day (C5, D-34) — for rumor-age / expire_claims


class ClaimTruthChangedPayload(BaseModel):
    v: int = 1
    claim_id: str
    truth: Truth
    cause: str = ""


class BeliefChangedPayload(BaseModel):
    v: int = 1
    actor_id: str
    claim_id: str
    # how strongly the actor holds the claim. Bounded at the sanctioned mint path so
    # extractor-produced garbage (>1, <0, NaN, inf) is rejected before reaching state.
    confidence: float = Field(ge=0.0, le=1.0)
    learned_from: str | None = None


def actor_created(
    *,
    actor_id: str,
    name: str,
    tier: int = 1,
    role: str = "",
    aliases: list[str] | None = None,
    caused_by: CausedBy | None = None,
    provenance: str = "",
    spec: dict[str, Any] | None = None,
    threat: str = "",
) -> DomainEvent:
    return DomainEvent(
        event_type="ActorCreated",
        entity_refs=[actor_id],
        caused_by=_default_cause(caused_by),
        payload=ActorCreatedPayload(
            actor_id=actor_id,
            name=name,
            tier=tier,
            role=role,
            aliases=aliases or [],
            provenance=provenance,
            spec=spec or {},
            threat=threat,
        ).model_dump(),
    )


def actor_threat_noted(
    *, actor_id: str, threat: str, caused_by: CausedBy | None = None
) -> DomainEvent:
    return DomainEvent(
        event_type="ActorThreatNoted",
        entity_refs=[actor_id],
        caused_by=_default_cause(caused_by),
        payload=ActorThreatNotedPayload(actor_id=actor_id, threat=threat).model_dump(),
    )


def actor_renamed(*, actor_id: str, name: str, caused_by: CausedBy | None = None) -> DomainEvent:
    return DomainEvent(
        event_type="ActorRenamed",
        entity_refs=[actor_id],
        caused_by=_default_cause(caused_by),
        payload=ActorRenamedPayload(actor_id=actor_id, name=name).model_dump(),
    )


class EntityAliasAddedPayload(BaseModel):
    """Another name an existing entity goes by (docs/12). Emitted by the extractor gauntlet when a
    partial-name mention resolves to a known actor (D-56) — so the link is auditable and the next
    exact mention (and recall's on-stage match) finds the actor directly."""

    v: int = 1
    entity_id: str
    alias: str


def entity_alias_added(
    *, entity_id: str, alias: str, caused_by: CausedBy | None = None
) -> DomainEvent:
    return DomainEvent(
        event_type="EntityAliasAdded",
        entity_refs=[entity_id],
        caused_by=_default_cause(caused_by),
        payload=EntityAliasAddedPayload(entity_id=entity_id, alias=alias).model_dump(),
    )


def actor_promoted(
    *, actor_id: str, from_tier: int, to_tier: int, reason: str, caused_by: CausedBy | None = None
) -> DomainEvent:
    return DomainEvent(
        event_type="ActorPromoted",
        entity_refs=[actor_id],
        caused_by=_default_cause(caused_by),
        payload=ActorPromotedPayload(
            actor_id=actor_id, from_tier=from_tier, to_tier=to_tier, reason=reason
        ).model_dump(),
    )


def claim_recorded(
    *,
    claim_id: str,
    statement: str,
    subject_refs: list[str] | None = None,
    truth: Truth = "unknown",
    origin: str = "",
    created_day: int = 0,
    caused_by: CausedBy | None = None,
) -> DomainEvent:
    refs = subject_refs or []
    return DomainEvent(
        event_type="ClaimRecorded",
        entity_refs=[claim_id, *refs],
        caused_by=_default_cause(caused_by),
        payload=ClaimRecordedPayload(
            claim_id=claim_id,
            statement=statement,
            subject_refs=refs,
            truth=truth,
            origin=origin,
            created_day=created_day,
        ).model_dump(),
    )


def claim_truth_changed(
    *, claim_id: str, truth: Truth, cause: str = "", caused_by: CausedBy | None = None
) -> DomainEvent:
    return DomainEvent(
        event_type="ClaimTruthChanged",
        entity_refs=[claim_id],
        caused_by=_default_cause(caused_by),
        payload=ClaimTruthChangedPayload(claim_id=claim_id, truth=truth, cause=cause).model_dump(),
    )


def belief_changed(
    *,
    actor_id: str,
    claim_id: str,
    confidence: float,
    learned_from: str | None = None,
    caused_by: CausedBy | None = None,
) -> DomainEvent:
    return DomainEvent(
        event_type="BeliefChanged",
        entity_refs=[actor_id, claim_id],
        caused_by=_default_cause(caused_by),
        payload=BeliefChangedPayload(
            actor_id=actor_id, claim_id=claim_id, confidence=confidence, learned_from=learned_from
        ).model_dump(),
    )


# --- Places: the slow-changing physical layer (docs/02, 12) ---
#
# Physical state is mutable via events — PlaceDestroyed/TerrainChanged are ordinary
# timeline events (D-4). The meteor test turns on exactly this: the crater is `true`
# on the aftermath branch and absent on a what-if fork taken before the strike.

PlaceKind = Literal["region", "settlement", "site"]
PlaceStatus = Literal["active", "destroyed"]


class PlaceCreatedPayload(BaseModel):
    v: int = 1
    place_id: str
    name: str
    kind: PlaceKind = "site"
    status: PlaceStatus = "active"
    description: str = ""
    provenance: str = ""  # D-108: "author" or "ai_backfill" (a pack); "" = not recorded


class PlaceStateChangedPayload(BaseModel):
    v: int = 1
    place_id: str
    changes: dict[str, Any] = Field(default_factory=dict)  # name/kind/status/description

    @model_validator(mode="after")
    def _validate_enum_changes(self) -> PlaceStateChangedPayload:
        # `changes` is deliberately open, but its enum-typed keys must clear the SAME bar
        # PlaceCreated does — otherwise the loose mutation path could project a status like
        # 'exploded' that state-checks (destroyed vs active — the meteor signal) misread.
        # Rejected at the sanctioned mint path, like BeliefChanged's confidence bound.
        for key, allowed in (("kind", get_args(PlaceKind)), ("status", get_args(PlaceStatus))):
            value = self.changes.get(key)
            if value is not None and value not in allowed:
                raise ValueError(f"invalid place {key} {value!r}; expected one of {allowed}")
        return self


class TerrainChangedPayload(BaseModel):
    v: int = 1
    place_id: str
    description: str
    effects: list[str] = Field(default_factory=list)


class PlaceDestroyedPayload(BaseModel):
    v: int = 1
    place_id: str
    cause: str = ""


def place_created(
    *,
    place_id: str,
    name: str,
    kind: PlaceKind = "site",
    status: PlaceStatus = "active",
    description: str = "",
    caused_by: CausedBy | None = None,
    provenance: str = "",
) -> DomainEvent:
    return DomainEvent(
        event_type="PlaceCreated",
        entity_refs=[place_id],
        caused_by=_default_cause(caused_by),
        payload=PlaceCreatedPayload(
            place_id=place_id,
            name=name,
            kind=kind,
            status=status,
            description=description,
            provenance=provenance,
        ).model_dump(),
    )


def place_state_changed(
    *, place_id: str, changes: dict[str, Any], caused_by: CausedBy | None = None
) -> DomainEvent:
    return DomainEvent(
        event_type="PlaceStateChanged",
        entity_refs=[place_id],
        caused_by=_default_cause(caused_by),
        payload=PlaceStateChangedPayload(place_id=place_id, changes=changes).model_dump(),
    )


def terrain_changed(
    *,
    place_id: str,
    description: str,
    effects: list[str] | None = None,
    caused_by: CausedBy | None = None,
) -> DomainEvent:
    return DomainEvent(
        event_type="TerrainChanged",
        entity_refs=[place_id],
        caused_by=_default_cause(caused_by),
        payload=TerrainChangedPayload(
            place_id=place_id, description=description, effects=effects or []
        ).model_dump(),
    )


def place_destroyed(
    *, place_id: str, cause: str = "", caused_by: CausedBy | None = None
) -> DomainEvent:
    return DomainEvent(
        event_type="PlaceDestroyed",
        entity_refs=[place_id],
        caused_by=_default_cause(caused_by),
        payload=PlaceDestroyedPayload(place_id=place_id, cause=cause).model_dump(),
    )


def history_cause(pass_: HistoryPass) -> CausedBy:
    """Provenance for a History-service event (seeding/adaptation/timeskip, docs/12)."""
    # Via model_validate on the wire shape so the `pass` alias sets history_pass cleanly.
    return CausedBy.model_validate({"kind": "history", "pass": pass_})


# --- Campaign lifecycle & PC binding (docs/12; the fork's adopt-as-PC / retire-to-NPC) ---
#
# "Is this actor a PC?" is not a global flag — it is answered per-branch by the campaign's
# PCBound/PCReleased history (docs/02): the SAME actor_id can be a PC on one fork (the player
# who continues) and an ordinary NPC on a sibling fork (where someone else plays). Emitter S.


class CampaignStartedPayload(BaseModel):
    v: int = 1
    campaign_id: str
    branch_id: str
    party: list[str] = Field(default_factory=list)  # PC actor ids
    ruleset_id: str = ""  # the ruleset this campaign is played under (docs/06, 12)
    ruleset_version: str = ""  # pinned at creation so a later play/fork rebinds the same ruleset
    seed: int = 0
    # D-112: the settings the campaign pinned for itself, or inherited from the story it was forked
    # from (a snapshot). None = it plays under its world's [ruleset.config].
    ruleset_config: dict[str, Any] | None = None
    # D-112: how this campaign's fights play — "auto" (resolved in one beat, D-29) or "turns" (a
    # player character's turns are the player's own choice, one beat each)
    encounters: str = "auto"


class CampaignEndedPayload(BaseModel):
    v: int = 1
    campaign_id: str
    outcome: str = ""
    marker_ref: str = ""


class PCBoundPayload(BaseModel):
    v: int = 1
    actor_id: str
    participant_id: str
    campaign_id: str


class PCReleasedPayload(BaseModel):
    v: int = 1
    actor_id: str
    participant_id: str
    campaign_id: str


def campaign_started(
    *,
    campaign_id: str,
    branch_id: str,
    party: list[str] | None = None,
    ruleset_id: str = "",
    ruleset_version: str = "",
    seed: int = 0,
    ruleset_config: dict[str, Any] | None = None,
    encounters: str = "auto",
    caused_by: CausedBy | None = None,
) -> DomainEvent:
    return DomainEvent(
        event_type="CampaignStarted",
        entity_refs=list(party or []),
        caused_by=_default_cause(caused_by),
        payload=CampaignStartedPayload(
            campaign_id=campaign_id,
            branch_id=branch_id,
            party=party or [],
            ruleset_id=ruleset_id,
            ruleset_version=ruleset_version,
            seed=seed,
            ruleset_config=ruleset_config,
            encounters=encounters,
        ).model_dump(),
    )


def campaign_ended(
    *,
    campaign_id: str,
    outcome: str = "",
    marker_ref: str = "",
    caused_by: CausedBy | None = None,
) -> DomainEvent:
    return DomainEvent(
        event_type="CampaignEnded",
        caused_by=_default_cause(caused_by),
        payload=CampaignEndedPayload(
            campaign_id=campaign_id, outcome=outcome, marker_ref=marker_ref
        ).model_dump(),
    )


def pc_bound(
    *, actor_id: str, participant_id: str, campaign_id: str, caused_by: CausedBy | None = None
) -> DomainEvent:
    return DomainEvent(
        event_type="PCBound",
        entity_refs=[actor_id],
        caused_by=_default_cause(caused_by),
        payload=PCBoundPayload(
            actor_id=actor_id, participant_id=participant_id, campaign_id=campaign_id
        ).model_dump(),
    )


def pc_released(
    *, actor_id: str, participant_id: str, campaign_id: str, caused_by: CausedBy | None = None
) -> DomainEvent:
    return DomainEvent(
        event_type="PCReleased",
        entity_refs=[actor_id],
        caused_by=_default_cause(caused_by),
        payload=PCReleasedPayload(
            actor_id=actor_id, participant_id=participant_id, campaign_id=campaign_id
        ).model_dump(),
    )


# --- Time & History adaptation (docs/12; the fork time-skip) ---


class TimeAdvancedPayload(BaseModel):
    v: int = 1
    from_day: int
    to_day: int
    reason: str = ""
    # Time passed in play (D-77): the words of the player's intent that passed it, and the beat.
    # Absent on a time-skip (the payload is dumped without them, so skip events are unchanged).
    evidence: str | None = None
    beat_id: str | None = None


class AdaptationAppliedPayload(BaseModel):
    v: int = 1
    trigger_refs: list[str] = Field(default_factory=list)
    scope: str = ""
    summary: str = ""


def time_advanced(
    *,
    from_day: int,
    to_day: int,
    reason: str = "",
    evidence: str | None = None,
    beat_id: str | None = None,
    caused_by: CausedBy | None = None,
) -> DomainEvent:
    payload = TimeAdvancedPayload(
        from_day=from_day, to_day=to_day, reason=reason, evidence=evidence, beat_id=beat_id
    )
    return DomainEvent(
        event_type="TimeAdvanced",
        world_time=WorldTime(day=to_day),
        caused_by=_default_cause(caused_by),
        payload=payload.model_dump(exclude_none=True),
    )


def adaptation_applied(
    *,
    trigger_refs: list[str] | None = None,
    scope: str = "",
    summary: str = "",
    to_day: int = 0,
    caused_by: CausedBy | None = None,
) -> DomainEvent:
    return DomainEvent(
        event_type="AdaptationApplied",
        world_time=WorldTime(day=to_day),
        caused_by=_default_cause(caused_by),
        payload=AdaptationAppliedPayload(
            trigger_refs=trigger_refs or [], scope=scope, summary=summary
        ).model_dump(),
    )


# --- Character sheets (docs/06, 12; ruleset-owned) ---
#
# The ruleset owns the sheet's SHAPE and SEMANTICS (docs/06 sheet_schema); the store AND the
# pipeline treat it as a fully opaque dict — the port fixes no shape (D-30, OQ-13 settled).
# Emitter R S. The PoC stores the FULL sheet per update (a whole-sheet replace, not the
# catalog's incremental "sheet_patch") — simplest sound rule until mechanics need partial patches.


class SheetUpdatedPayload(BaseModel):
    v: int = 1
    actor_id: str
    ruleset_id: str = ""
    sheet: dict[str, Any] = Field(default_factory=dict)


class CheckResolvedPayload(BaseModel):
    """A free-roam check's outcome (D-64), in the RULESET's own band (`success`/`failure`,
    `miss`/`partial`/`full`, `fail`/`success`/`triumph`). Committed so a world's reaction rules
    can answer a check (a heat meter that rises on every failure) and the log shows the roll."""

    v: int = 1
    actor_id: str
    affordance: str
    outcome: str
    trace: str = ""
    # D-112: the part of the check the ruleset says a player may see (the acting character's own
    # dice and band); None when it declares none. Sent to players only for their own PC's checks.
    player_view: dict[str, Any] | None = None
    # D-130: what the game handed the ruleset for this check (a need, a mood: the game's own
    # words). Present only when it handed something, so an older log's checks read unchanged.
    modifiers: dict[str, Any] | None = None


def gear_item(entry: str | dict[str, Any]) -> tuple[str, dict[str, Any], str]:
    """A starting-gear entry (D-97, D-112) as (name, data, kind): a bare name, or
    `{name, data, kind?}` (D-113: `kind: "chosen"` marks a holding a player chose at start)."""
    if isinstance(entry, str):
        return entry, {}, ""
    return str(entry.get("name", "")), dict(entry.get("data") or {}), str(entry.get("kind", ""))


def check_resolved(
    *,
    actor_id: str,
    affordance: str,
    outcome: str,
    trace: str = "",
    player_view: dict[str, Any] | None = None,
    caused_by: CausedBy | None = None,
    modifiers: dict[str, Any] | None = None,
) -> DomainEvent:
    payload = CheckResolvedPayload(
        actor_id=actor_id,
        affordance=affordance,
        outcome=outcome,
        trace=trace,
        player_view=player_view,
        modifiers=modifiers or None,
    ).model_dump()
    if payload["modifiers"] is None:  # the key exists only on a check that was handed some
        del payload["modifiers"]
    return DomainEvent(
        event_type="CheckResolved",
        entity_refs=[actor_id],
        caused_by=_default_cause(caused_by),
        payload=payload,
    )


def sheet_updated(
    *,
    actor_id: str,
    sheet: dict[str, Any],
    ruleset_id: str = "",
    caused_by: CausedBy | None = None,
) -> DomainEvent:
    return DomainEvent(
        event_type="SheetUpdated",
        entity_refs=[actor_id],
        caused_by=_default_cause(caused_by),
        payload=SheetUpdatedPayload(
            actor_id=actor_id, ruleset_id=ruleset_id, sheet=sheet
        ).model_dump(),
    )


def ruleset_cause(encounter_id: str) -> CausedBy:
    """Provenance for a ruleset-emitted effect inside an encounter (docs/12, D-26)."""
    return CausedBy(kind="ruleset", encounter_id=encounter_id)


def external_cause(encounter_id: str) -> CausedBy:
    """Provenance for facts distilled from an EXTERNAL game's outcome bundle — the Chronicler
    external trust tier, emitter E (docs/12, 13, D-25). Distinct from the ruleset (Uro's own)."""
    return CausedBy(kind="external", encounter_id=encounter_id)


# --- Encounter mode & mechanical effects (docs/06, 12; emitter R for in-process resolution) ---
#
# Harm reaches the timeline as the ruleset's OPAQUE final SheetUpdated (D-30) — game-agnostic,
# no hp assumption. ItemTransferred moves ownership; ActorDied is a ruleset-agnostic lifecycle
# trace. Injuries and loot persist into later free-roam. ActorDamaged (below) is LEGACY: the
# pre-Phase-6 d20 runner emitted it per hit and the projector reduced hp; the current runner does
# NOT emit it. Its payload + a replay-compat projector handler are retained ONLY so old d20 fight
# logs still rebuild by replay (docs/12). New/other rulesets never use it.


class ActorDamagedPayload(BaseModel):
    v: int = 1
    actor_id: str
    amount: int
    source: str = ""
    trace: str = ""


class ActorDiedPayload(BaseModel):
    v: int = 1
    actor_id: str
    cause: str = ""


class ItemCreatedPayload(BaseModel):
    v: int = 1
    item_id: str
    name: str
    owner_ref: str = ""
    kind: str = ""
    data: dict[str, Any] = Field(default_factory=dict)  # D-112: opaque, a pack's or a ruleset's


class ItemTransferredPayload(BaseModel):
    v: int = 1
    item_id: str
    from_ref: str = ""
    to_ref: str = ""
    means: str = ""


class EncounterStartedPayload(BaseModel):
    v: int = 1
    encounter_id: str
    participants: list[str] = Field(default_factory=list)
    # No `initiative` field: turn ordering (if any) is ruleset-internal state (D-30) — d20 has
    # initiative, PbtA does not. The old d20-shaped field was orphaned when the runner stopped
    # introspecting encounter state; removed so the shared event names no game-specific mechanic.
    # D-112, an encounter played turn by turn: it pauses on a player character's turn, and each
    # later beat rebuilds its state by replaying it from here — the seed its dice come from, the
    # combatants as they entered (sheets and holdings) — and the choices its players made.
    interactive: bool = False
    seed: int | None = None
    combatants: list[dict[str, Any]] = Field(default_factory=list)
    ruleset_id: str = ""  # the ruleset that must replay it (a turn-by-turn fight only)


class EncounterTurnTakenPayload(BaseModel):
    v: int = 1
    encounter_id: str
    actor_id: str
    action: str
    result: str = ""
    trace: str = ""
    # D-112: the action a PLAYER chose on this turn (kind, target, data), recorded so the turn
    # replays; None for a turn the ruleset's own `npc_action` decided (that replays by itself).
    chosen: dict[str, Any] | None = None
    # D-118: whom the action was done to ("" for none), who was no longer standing after it, and
    # the part of a player's own turn their ruleset lets them see. All optional: a fight recorded
    # before D-118 has none of them, and replays the same.
    target_id: str = ""
    out: list[str] = Field(default_factory=list)
    player_view: dict[str, Any] | None = None
    # D-119: other fighters' own rolls resolved on this turn (a round resolved all at once):
    # actor id → {"result", "player_view"}. Each is for that fighter's player only.
    views: dict[str, dict[str, Any]] = Field(default_factory=dict)


class EncounterJoinedPayload(BaseModel):
    """A combatant entered a fight played turn by turn after it began (D-114): which side, and the
    combatant as it entered (sheet, holdings), so the fight replays with the join in its place
    among the turns."""

    v: int = 1
    encounter_id: str
    actor_id: str
    team: str
    combatant: dict[str, Any] = Field(default_factory=dict)


class EncounterEndedPayload(BaseModel):
    v: int = 1
    encounter_id: str
    outcome: dict[str, Any] = Field(default_factory=dict)


class ModeChangedPayload(BaseModel):
    v: int = 1
    from_mode: str
    to_mode: str
    cause: str = ""


def actor_damaged(
    *,
    actor_id: str,
    amount: int,
    source: str = "",
    trace: str = "",
    caused_by: CausedBy | None = None,
) -> DomainEvent:
    return DomainEvent(
        event_type="ActorDamaged",
        entity_refs=[actor_id],
        caused_by=_default_cause(caused_by),
        payload=ActorDamagedPayload(
            actor_id=actor_id, amount=amount, source=source, trace=trace
        ).model_dump(),
    )


def actor_died(*, actor_id: str, cause: str = "", caused_by: CausedBy | None = None) -> DomainEvent:
    return DomainEvent(
        event_type="ActorDied",
        entity_refs=[actor_id],
        caused_by=_default_cause(caused_by),
        payload=ActorDiedPayload(actor_id=actor_id, cause=cause).model_dump(),
    )


def item_created(
    *,
    item_id: str,
    name: str,
    owner_ref: str = "",
    kind: str = "",
    data: dict[str, Any] | None = None,
    caused_by: CausedBy | None = None,
) -> DomainEvent:
    return DomainEvent(
        event_type="ItemCreated",
        entity_refs=[item_id, owner_ref] if owner_ref else [item_id],
        caused_by=_default_cause(caused_by),
        payload=ItemCreatedPayload(
            item_id=item_id, name=name, owner_ref=owner_ref, kind=kind, data=data or {}
        ).model_dump(),
    )


def item_transferred(
    *,
    item_id: str,
    from_ref: str = "",
    to_ref: str = "",
    means: str = "",
    caused_by: CausedBy | None = None,
) -> DomainEvent:
    return DomainEvent(
        event_type="ItemTransferred",
        entity_refs=[item_id, from_ref, to_ref],
        caused_by=_default_cause(caused_by),
        payload=ItemTransferredPayload(
            item_id=item_id, from_ref=from_ref, to_ref=to_ref, means=means
        ).model_dump(),
    )


def encounter_started(
    *,
    encounter_id: str,
    participants: list[str],
    interactive: bool = False,
    seed: int | None = None,
    combatants: list[dict[str, Any]] | None = None,
    ruleset_id: str = "",
    caused_by: CausedBy | None = None,
) -> DomainEvent:
    return DomainEvent(
        event_type="EncounterStarted",
        entity_refs=list(participants),
        caused_by=_default_cause(caused_by),
        payload=EncounterStartedPayload(
            encounter_id=encounter_id,
            participants=participants,
            interactive=interactive,
            seed=seed,
            combatants=combatants or [],
            ruleset_id=ruleset_id,
        ).model_dump(),
    )


def encounter_turn_taken(
    *,
    encounter_id: str,
    actor_id: str,
    action: str,
    result: str = "",
    trace: str = "",
    chosen: dict[str, Any] | None = None,
    target_id: str = "",
    out: list[str] | None = None,
    player_view: dict[str, Any] | None = None,
    views: dict[str, dict[str, Any]] | None = None,
    caused_by: CausedBy | None = None,
) -> DomainEvent:
    return DomainEvent(
        event_type="EncounterTurnTaken",
        entity_refs=[actor_id],
        caused_by=_default_cause(caused_by),
        payload=EncounterTurnTakenPayload(
            encounter_id=encounter_id,
            actor_id=actor_id,
            action=action,
            result=result,
            trace=trace,
            chosen=chosen,
            target_id=target_id,
            out=out or [],
            player_view=player_view,
            views=views or {},
        ).model_dump(),
    )


def encounter_joined(
    *,
    encounter_id: str,
    actor_id: str,
    team: str,
    combatant: dict[str, Any],
    caused_by: CausedBy | None = None,
) -> DomainEvent:
    return DomainEvent(
        event_type="EncounterJoined",
        entity_refs=[actor_id],
        caused_by=_default_cause(caused_by),
        payload=EncounterJoinedPayload(
            encounter_id=encounter_id, actor_id=actor_id, team=team, combatant=combatant
        ).model_dump(),
    )


def encounter_ended(
    *, encounter_id: str, outcome: dict[str, Any], caused_by: CausedBy | None = None
) -> DomainEvent:
    return DomainEvent(
        event_type="EncounterEnded",
        caused_by=_default_cause(caused_by),
        payload=EncounterEndedPayload(encounter_id=encounter_id, outcome=outcome).model_dump(),
    )


def mode_changed(
    *, from_mode: str, to_mode: str, cause: str = "", caused_by: CausedBy | None = None
) -> DomainEvent:
    return DomainEvent(
        event_type="ModeChanged",
        caused_by=_default_cause(caused_by),
        payload=ModeChangedPayload(from_mode=from_mode, to_mode=to_mode, cause=cause).model_dump(),
    )


# --- World-building: factions, edges (the graph), threads, History seeding (docs/02, 09, 12) ---


class FactionCreatedPayload(BaseModel):
    v: int = 1
    faction_id: str
    name: str
    kind: str = "faction"  # or "religion" (docs/02)
    description: str = ""
    provenance: str = ""  # D-108: "author" or "ai_backfill" (a pack); "" = not recorded


class EdgeAddedPayload(BaseModel):
    v: int = 1
    src: str
    rel_type: str  # member_of | located_in | at_war_with | rules | owns | knows | …
    dst: str
    weight: float = 1.0
    attrs: dict[str, Any] = Field(default_factory=dict)


class EdgeRemovedPayload(BaseModel):
    v: int = 1
    src: str
    rel_type: str
    dst: str


ThreadState = Literal["dormant", "offered", "active", "resolved", "dead"]


class ThreadCreatedPayload(BaseModel):
    v: int = 1
    thread_id: str
    stakes: str
    state: str = "dormant"
    originator: str = ""
    provenance: str = "author"  # "ai_backfill" for machine-generated seeds (docs/09)
    ends_in_play: bool = False  # D-162: the story may settle it, though an author wrote it


class ThreadStateChangedPayload(BaseModel):
    v: int = 1
    thread_id: str
    to_state: ThreadState
    from_state: str = ""  # advisory (what the emitter believed it was); state is set to to_state


class CounterChangedPayload(BaseModel):
    """The Computation Layer's numeric state (docs/19, D-34): a bounded integer counter keyed by
    (scope_ref, key). Carries the ABSOLUTE value, never a delta (a delta double-counts on replay);
    the projector UPSERTs by (branch, scope_ref, key) and preserves created_day. Bookkeeping DATA —
    structurally never canon: this event can only ever touch proj_counters."""

    v: int = 1
    scope_ref: str
    key: str
    to_value: int
    created_day: int = 0
    updated_day: int = 0


class HistorySeededPayload(BaseModel):
    v: int = 1
    seed: int
    simulated_years: int = 0
    era_summary: str = ""


def faction_created(
    *,
    faction_id: str,
    name: str,
    kind: str = "faction",
    description: str = "",
    caused_by: CausedBy | None = None,
    provenance: str = "",
) -> DomainEvent:
    return DomainEvent(
        event_type="FactionCreated",
        entity_refs=[faction_id],
        caused_by=_default_cause(caused_by),
        payload=FactionCreatedPayload(
            faction_id=faction_id,
            name=name,
            kind=kind,
            description=description,
            provenance=provenance,
        ).model_dump(),
    )


def edge_added(
    *,
    src: str,
    rel_type: str,
    dst: str,
    weight: float = 1.0,
    attrs: dict[str, Any] | None = None,
    caused_by: CausedBy | None = None,
) -> DomainEvent:
    return DomainEvent(
        event_type="EdgeAdded",
        entity_refs=[src, dst],
        caused_by=_default_cause(caused_by),
        payload=EdgeAddedPayload(
            src=src, rel_type=rel_type, dst=dst, weight=weight, attrs=attrs or {}
        ).model_dump(),
    )


def edge_updated(
    *,
    src: str,
    rel_type: str,
    dst: str,
    weight: float = 1.0,
    attrs: dict[str, Any] | None = None,
    caused_by: CausedBy | None = None,
) -> DomainEvent:
    return DomainEvent(
        event_type="EdgeUpdated",
        entity_refs=[src, dst],
        caused_by=_default_cause(caused_by),
        payload=EdgeAddedPayload(
            src=src, rel_type=rel_type, dst=dst, weight=weight, attrs=attrs or {}
        ).model_dump(),
    )


def edge_removed(
    *, src: str, rel_type: str, dst: str, caused_by: CausedBy | None = None
) -> DomainEvent:
    return DomainEvent(
        event_type="EdgeRemoved",
        entity_refs=[src, dst],
        caused_by=_default_cause(caused_by),
        payload=EdgeRemovedPayload(src=src, rel_type=rel_type, dst=dst).model_dump(),
    )


def thread_created(
    *,
    thread_id: str,
    stakes: str,
    state: str = "dormant",
    originator: str = "",
    provenance: str = "author",
    ends_in_play: bool = False,
    caused_by: CausedBy | None = None,
) -> DomainEvent:
    return DomainEvent(
        event_type="ThreadCreated",
        entity_refs=[thread_id],
        caused_by=_default_cause(caused_by),
        payload=ThreadCreatedPayload(
            thread_id=thread_id,
            stakes=stakes,
            state=state,
            originator=originator,
            provenance=provenance,
            ends_in_play=ends_in_play,
        ).model_dump(),
    )


def thread_state_changed(
    *,
    thread_id: str,
    to_state: ThreadState,
    from_state: str = "",
    caused_by: CausedBy | None = None,
) -> DomainEvent:
    """Advance a thread through its lifecycle (dormant→offered→active→resolved/dead, docs/12).
    The Reaction Layer (docs/17) emits it with `caused_by=module_cause(...)`; the extractor gauntlet
    emits only `→ resolved`, for a live EMERGENT thread the narration settles (D-52), or one
    its author lets play end (D-162)."""
    return DomainEvent(
        event_type="ThreadStateChanged",
        entity_refs=[thread_id],
        caused_by=_default_cause(caused_by),
        payload=ThreadStateChangedPayload(
            thread_id=thread_id, to_state=to_state, from_state=from_state
        ).model_dump(),
    )


def counter_changed(
    *,
    scope_ref: str,
    key: str,
    to_value: int,
    created_day: int = 0,
    updated_day: int = 0,
    caused_by: CausedBy | None = None,
) -> DomainEvent:
    """Set a bounded integer counter to its ABSOLUTE value (docs/19, D-34). Emitted only by the
    Reaction Layer gauntlet (`caused_by=module_cause(...)`); the projector UPSERTs proj_counters by
    (branch, scope_ref, key) and preserves created_day, so replay/fork re-apply idempotently."""
    return DomainEvent(
        event_type="CounterChanged",
        entity_refs=[scope_ref],
        caused_by=_default_cause(caused_by),
        payload=CounterChangedPayload(
            scope_ref=scope_ref,
            key=key,
            to_value=to_value,
            created_day=created_day,
            updated_day=updated_day,
        ).model_dump(),
    )


def history_seeded(
    *,
    seed: int,
    simulated_years: int = 0,
    era_summary: str = "",
    caused_by: CausedBy | None = None,
) -> DomainEvent:
    return DomainEvent(
        event_type="HistorySeeded",
        caused_by=_default_cause(caused_by),
        payload=HistorySeededPayload(
            seed=seed, simulated_years=simulated_years, era_summary=era_summary
        ).model_dump(),
    )
