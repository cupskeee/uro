"""ProjectionQueries port (docs/02, 07).

Read-side of the timeline: structured recall (docs/04) and the extractor's
contradiction check (docs/05, 13) query current state through this port, never
by touching projection tables directly. The Postgres store implements it
alongside EventStore for Phase 1's single store.
"""

from __future__ import annotations

from typing import Any, Protocol

from uro_core.domain.extraction_policy import ExtractionPolicy
from uro_core.ports.event_store import EventStore
from uro_core.ports.model_registry import ModelRegistry
from uro_core.ports.outbox import OutboxStore
from uro_core.ports.participant import ParticipantMemory
from uro_core.ports.tokens import SessionTokenStore
from uro_core.ports.vector import VectorIndex
from uro_core.timeline.models import (
    ActorView,
    BeliefView,
    ClaimView,
    EdgeView,
    FactionView,
    PlaceView,
    RulesetPin,
    ThreadView,
)


class ProjectionQueries(Protocol):
    async def get_actor(self, branch_id: str, actor_id: str) -> ActorView | None: ...

    async def get_place(self, branch_id: str, place_id: str) -> PlaceView | None: ...

    async def list_places(self, branch_id: str) -> list[PlaceView]: ...

    async def list_factions(self, branch_id: str) -> list[FactionView]: ...

    async def get_faction(self, branch_id: str, faction_id: str) -> FactionView | None: ...

    async def list_edges(self, branch_id: str, rel_type: str | None = None) -> list[EdgeView]: ...

    async def edges_from(self, branch_id: str, src: str) -> list[EdgeView]: ...

    async def list_threads(self, branch_id: str) -> list[ThreadView]: ...

    async def get_counter(self, branch_id: str, scope_ref: str, key: str) -> int:
        """A Computation-Layer integer counter (docs/19, D-34); 0 when absent."""
        ...

    async def list_counters(self, branch_id: str, scope_ref: str) -> list[tuple[str, int]]:
        """All (key, value) counters on a scope entity, ordered by key (deterministic)."""
        ...

    async def query_across(
        self, branch_ids: list[str], sections: list[str]
    ) -> dict[str, dict[str, list[dict[str, Any]]]]:
        """Read projection `sections` across many branches, one query per section (docs/18 B5) →
        {branch_id: {section: [rows]}} — the aggregate read a branch tree view needs."""
        ...

    async def state_at(
        self, world_id: str, ref: str, sections: list[str]
    ) -> tuple[str, dict[str, list[dict[str, Any]]]]:
        """Projection `sections` as they stood at any commit of the world (a marker, a commit id, or
        a unique prefix) → `(commit_id, {section: rows})`. Read-only: materialized like a fork,
        then discarded."""
        ...

    async def diff_branches(
        self, branch_a: str, branch_b: str, sections: list[str] | None = None
    ) -> dict[str, dict[str, list[dict[str, Any]]]]:
        """What differs between two branches, per section: {section: {added, removed, changed}}
        (docs/18 B5). Read-only."""
        ...

    async def world_style(self, branch_id: str) -> tuple[str, dict[str, str]]:
        """The narrator style (tone joined) + prompt-template overrides for a branch's world
        (docs/09), from its WorldGenesis. ('', {}) for a world created without a pack."""
        ...

    async def world_ruleset(self, branch_id: str) -> RulesetPin:
        """The ruleset a branch's world declares — id, version, settings (docs/06, D-30, D-62) —
        from its WorldGenesis. An empty pin for a world with none → the registry default."""
        ...

    async def world_clock(self, branch_id: str) -> dict[str, Any]:
        """The branch's world's `[clock]` settings (D-80), from its WorldGenesis. {} = the
        defaults, for a world with none (or created before D-80)."""
        ...

    async def world_characters(self, branch_id: str) -> list[dict[str, Any]]:
        """The player characters a branch's world suggests (D-113)."""
        ...

    async def world_starting_gear(self, branch_id: str) -> list[str | dict[str, Any]]:
        """The items a fresh PC carries in the branch's world (D-97), from its WorldGenesis. []
        for a world that names none (or was created before D-97)."""
        ...

    async def world_pacing(self, branch_id: str) -> dict[str, Any]:
        """The branch's world's `[pacing]` settings (D-95), from its WorldGenesis. {} = the
        defaults, for a world with none (or created before D-95)."""
        ...

    async def world_rule_pack(self, branch_id: str) -> dict[str, Any]:
        """The branch's world's Reaction-Layer rule pack (docs/17), from its WorldGenesis, inline.
        {} for a world with no rule pack — the caller short-circuits (no reactions)."""
        ...

    async def current_world_time(self, branch_id: str) -> int:
        """The branch's latest in-fiction day (max over its ancestry; 0 if unset)."""
        ...

    async def get_sheet(self, branch_id: str, actor_id: str) -> dict[str, Any] | None:
        """An actor's ruleset character sheet as a raw dict (docs/06); None if unsheeted."""
        ...

    async def is_pc(self, branch_id: str, actor_id: str) -> bool:
        """Per-branch PC-ness (docs/02): the same actor is a PC on one fork, an NPC on
        a sibling — answered by PCBound/PCReleased history, never a global flag."""
        ...

    async def active_pcs(self, branch_id: str) -> list[str]: ...

    async def campaign_pc(self, campaign_id: str) -> str | None: ...

    async def pc_for_participant(self, campaign_id: str, participant_id: str) -> str | None:
        """The active PC a SPECIFIC participant drives on a campaign (docs/08, OQ-7) — the actor a
        beat by that participant is planned and resolved as. Multiplayer: a party of N participants
        each drive their own PC; the pipeline keys off the ACTING participant, not one campaign-wide
        PC (`campaign_pc` is only the solo fallback). None if the participant has no binding."""
        ...

    async def campaign_pcs(self, campaign_id: str) -> list[str]:
        """All active PC actor ids on the campaign's branch (OQ-7). The count decides an unbound
        participant's fallback: 0 → no-PC campaign; 1 → solo fallback; ≥2 → party (refuse)."""
        ...

    async def has_seat(self, campaign_id: str, participant_id: str) -> bool:
        """Whether a participant has a character in this campaign, or had one before it was
        released, whoever plays it now (D-141): who may read its story."""
        ...

    async def pc_seats(self, campaign_id: str) -> list[str]:
        """Participant ids seated as active PCs, in DURABLE BIND ORDER (docs/18 B10, D-39) — the
        arbiter ring order, recovered from the PCBound/PCReleased log so it is stable across
        reconnect/restart (unlike live WS-connect race order) WITHOUT event-sourcing any turn state
        (D-31 kept). First-ever-PCBound-per-participant order; a released participant is dropped, a
        re-bound one returns to its ORIGINAL seat; branch-scoped to the campaign's own branch."""
        ...

    async def items_owned_by(self, branch_id: str, owner_ref: str) -> list[str]: ...

    async def open_encounters(
        self, branch_id: str
    ) -> list[tuple[dict[str, Any], list[dict[str, Any]]]]:
        """The fights being played turn by turn on the branch (D-112): each start and its log in
        order, turns and later joins (D-114: an EncounterJoined payload carries `combatant`)."""
        ...

    async def holdings(self, branch_id: str, owner_ref: str) -> list[dict[str, Any]]:
        """What an actor holds (D-112): `{item_id, name, data}` per item, by id."""
        ...

    async def actor_spec(self, branch_id: str, actor_id: str) -> tuple[dict[str, Any], str]:
        """An actor's spec and threat word (D-112); ({}, "") for none."""
        ...

    async def inherited_ruleset_pin(self, branch_id: str) -> RulesetPin | None:
        """The ruleset pin a fork carries from the story it came from (D-112), or None."""
        ...

    async def character_frozen(self, branch_id: str, actor_id: str) -> str | None:
        """Why a PC's build can no longer change (D-112), or None while it can."""
        ...

    async def get_item(self, branch_id: str, item_id: str) -> dict[str, Any] | None: ...

    async def find_actor_by_name(self, branch_id: str, name: str) -> ActorView | None:
        """Match by name (case-insensitive) or alias — the seed of entity resolution."""
        ...

    async def list_actors(self, branch_id: str) -> list[ActorView]: ...

    async def get_claim(self, branch_id: str, claim_id: str) -> ClaimView | None: ...

    async def list_claims(self, branch_id: str) -> list[ClaimView]: ...

    async def recent_claims(
        self, branch_id: str, limit: int, *, exclude_origins: tuple[str, ...] = ()
    ) -> list[ClaimView]:
        """The claims recorded in the branch's latest commits (along its own history), newest
        first, each once and as it stands now — at most `limit`, counted after leaving out
        `exclude_origins`."""
        ...

    async def claims_about(self, branch_id: str, entity_ref: str) -> list[ClaimView]:
        """Claims whose subject_refs include the entity — the spine of structured recall."""
        ...

    async def beliefs_of(self, branch_id: str, actor_id: str) -> list[BeliefView]: ...

    async def fact_consistency(self, branch_id: str) -> tuple[int, int]:
        """Thesis PROXY metric T2: (survived, total) narrator-asserted claims.

        A narrator claim that survives as `truth=true` counts; one downgraded to `unknown`
        (the extractor flagged it as contradicting a recalled claim) does not. A narrator fact a
        later change superseded (D-70, now `false`) left the world legitimately and counts neither
        way. This is a
        proxy, not verification: it only catches contradictions the extractor self-flagged
        against *recalled* state — not all narration-vs-ground-truth disagreement. Best
        read as a regression trend. A real cross-check pass is future work.
        """
        ...


class EngineStore(
    EventStore,
    ProjectionQueries,
    VectorIndex,
    ParticipantMemory,
    SessionTokenStore,
    ModelRegistry,
    OutboxStore,
    Protocol,
):
    """The read+write surface the engine needs: timeline (EventStore) + projection
    queries + semantic memory (VectorIndex) + participant memory (docs/18 B8) +
    session tokens (docs/18 B10) + the model-connection registry (D-47) + the outbox (D-57,
    D-67). The Postgres
    store satisfies it structurally; Phase 1 has one store."""

    async def get_extraction_policy(self) -> ExtractionPolicy:
        """The instance's emergent-extraction policy (D-49) — which categories play may create.
        Defaults to all-on if the row/table is absent (pre-migration or first run)."""
        ...

    async def set_extraction_policy(self, policy: ExtractionPolicy) -> None:
        """Replace the instance's emergent-extraction policy (D-49)."""
        ...
