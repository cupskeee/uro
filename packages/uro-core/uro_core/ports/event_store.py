"""EventStore port (docs/01, 07).

The core ring (engines, pipeline) depends only on this Protocol — never on the
Postgres adapter that implements it. Phase 0 surface: create worlds/campaigns,
append a beat commit, and read recent beats back from the log (the resume path).
"""

from __future__ import annotations

from typing import Any, Protocol

from uro_core.domain.events import BeatResolvedPayload, CausedBy, DomainEvent
from uro_core.export import (
    BundleCommit,
    BundleEvent,
    WorldBundle,  # a whole world's portable, hash-chained bundle (export/import)
)
from uro_core.metering import LLMCall
from uro_core.timeline.beats import BeatRecord
from uro_core.timeline.models import (
    Branch,
    BranchInfo,
    Campaign,
    Commit,
    LineageEntry,
    LogCheck,
    Marker,
    World,
)


class EventStore(Protocol):
    async def create_world(
        self,
        name: str,
        *,
        tone: list[str] | None = None,
        prompt_overrides: dict[str, str] | None = None,
        ruleset_id: str = "",
        ruleset_version: str = "",
        rule_pack: dict[str, Any] | None = None,
        extra_events: list[DomainEvent] | None = None,
        ruleset_config: dict[str, Any] | None = None,
        clock: dict[str, Any] | None = None,
        pacing: dict[str, Any] | None = None,
        starting_gear: list[str | dict[str, Any]] | None = None,
        description: str = "",
        content: dict[str, Any] | None = None,
        manifest: dict[str, Any] | None = None,
        characters: list[dict[str, Any]] | None = None,
    ) -> World:
        """Create a world: its `main` branch and a `WorldGenesis` genesis commit (carrying the
        pack's tone + prompt overrides + Reaction-Layer rule pack, plus any `extra_events` —
        world-pack import passes the authored seed events, docs/09, 17)."""
        ...

    async def get_world_by_name(self, name: str) -> World | None: ...

    async def get_world(self, world_id: str) -> World | None: ...

    async def list_worlds(self) -> list[World]:
        """All worlds, ordered by id — the read behind `GET /worlds` (docs/18 B3)."""
        ...

    async def world_manifest(self, world_id: str) -> dict[str, Any]:
        """The manifest the world was made from (D-104), as its WorldGenesis keeps it; {} when
        it keeps none (made without a pack, or before worlds kept it)."""
        ...

    async def create_campaign(
        self, world_id: str, branch_id: str, *, seed: int = 0
    ) -> Campaign: ...

    async def get_campaign(self, campaign_id: str) -> Campaign | None: ...

    async def list_campaigns(self, world_id: str | None = None) -> list[Campaign]:
        """All campaigns, optionally scoped to a world (docs/18 B3). Ordered by id."""
        ...

    async def start_campaign(
        self,
        world_id: str,
        branch_id: str,
        *,
        participant_id: str,
        adopt_actor_id: str | None = None,
        new_pc_name: str | None = None,
        new_pc_id: str | None = None,
        pc_sheet: dict[str, Any] | None = None,
        starting_items: list[str | dict[str, Any]] | None = None,
        ruleset_id: str = "",
        ruleset_version: str = "",
        seed: int = 0,
        ruleset_config: dict[str, Any] | None = None,
        encounters: str = "auto",
    ) -> Campaign:
        """Create a campaign on a branch and bind its PC (adopt an existing actor or make
        a fresh one), optionally with a ruleset-built character sheet — CampaignStarted +
        PCBound (+ SheetUpdated) as events (docs/03, 06, 12)."""
        ...

    async def bind_pc(
        self,
        campaign_id: str,
        participant_id: str,
        *,
        adopt_actor_id: str | None = None,
        new_pc_name: str | None = None,
        new_pc_id: str | None = None,
        pc_sheet: dict[str, Any] | None = None,
        starting_items: list[str | dict[str, Any]] | None = None,
        ruleset_id: str = "",
    ) -> str:
        """Seat an ADDITIONAL participant's PC on a live campaign (the party-join primitive,
        docs/08 OQ-7); idempotent. Returns the bound PC actor_id."""
        ...

    async def end_campaign(
        self, campaign_id: str, marker_name: str, *, outcome: str = ""
    ) -> Marker:
        """End a campaign: release its PCs to NPCs, mark + snapshot the closing commit."""
        ...

    async def time_skip(self, branch_id: str, days: int, *, reason: str = "time-skip") -> Commit:
        """Advance in-fiction time on a branch (TimeAdvanced + AdaptationApplied header)."""
        ...

    async def advance_day(
        self,
        branch_id: str,
        *,
        based_on_day: int | None,
        days: int,
        reason: str,
        evidence: str,
        caused_by: CausedBy,
        beat_id: str | None = None,
    ) -> Commit | None:
        """Time passed in play (D-77): commit one TimeAdvanced of `days`. With `based_on_day`, only
        if the branch is still on that day (compare-and-set under the branch lock) — a concurrent
        skip or another beat's advance makes it commit nothing; with None, from whatever day the
        branch is on (D-80, a game's own call). No AdaptationApplied header (not a skip)."""
        ...

    async def current_world_time(self, branch_id: str) -> int: ...

    async def current_world_time_batch(self, branch_ids: list[str]) -> dict[str, int]:
        """Batch `current_world_time`: branch_id → in-fiction day. A branch with no world_time
        events yet is ABSENT from the map (callers default it to 0). Empty input → {}."""
        ...

    async def append_beat(
        self,
        branch_id: str,
        events: list[DomainEvent],
        *,
        expected_head: str | None = None,
        sheets_read: dict[str, dict[str, Any] | None] | None = None,
    ) -> Commit:
        """Append one beat commit to the branch head and advance it — one transaction. A sheet or a
        counter is written whole, so a writer that worked it out from what it read says what that
        was (D-139): `expected_head`, the head it read at, or `sheets_read`, the sheets themselves
        (None: the actor had none). `StaleStateError`, and nothing saved, if either has changed."""
        ...

    async def amend_sheet(
        self, branch_id: str, actor_id: str, expected: dict[str, Any], events: list[DomainEvent]
    ) -> Commit:
        """Commit a change if the actor's sheet is still `expected` (D-113); else `ValueError`."""
        ...

    async def append_fight_beat(
        self, branch_id: str, encounter_id: str, turns_seen: int, events: list[DomainEvent]
    ) -> Commit:
        """Commit a fight's beat if its log still has `turns_seen` entries (D-112): turns AND
        joins, as `open_encounters` returns them (D-114)."""
        ...

    async def amend_character(
        self, branch_id: str, actor_id: str, events: list[DomainEvent], *, renames: bool = False
    ) -> Commit:
        """Commit a change to a PC's build while it is open (D-112); `ValueError` names why not."""
        ...

    async def days_since_last_beat(self, branch_id: str) -> int:
        """In-fiction days the clock moved OUTSIDE play since the branch's newest beat (D-84): the
        days of every TimeAdvanced after it, except an intent's own (caused by `player_action`
        with reason `play`, which its beat already narrated). 0 when there's no beat yet."""
        ...

    async def synopses(
        self, branch_id: str, *, skip: int, first: int, last: int
    ) -> list[BeatResolvedPayload]:
        """The beats behind the newest `skip`, oldest first, that have a synopsis (D-146): the
        `first` ones the story opened with and the `last` ones before the window. Their narration
        is left out."""
        ...

    async def beat_records(self, branch_id: str, limit: int) -> list[BeatRecord]:
        """The last `limit` beats, oldest first, each with what its commit said (D-115): checks,
        mode, what it created, the plots that moved until the next beat (`timeline/beats.py`)."""
        ...

    async def recent_beats(self, branch_id: str, limit: int) -> list[BeatResolvedPayload]:
        """The last `limit` BeatResolved payloads on the branch, oldest-first.

        Reconstructed by walking the commit chain from the branch head — this is
        what makes a resumed session pick up from the log, not from process memory.
        """
        ...

    async def record_llm_call(self, call: LLMCall) -> None:
        """Record one stage-tagged LLM call for usage metering (docs/07, D-14)."""
        ...

    async def usage_by_stage(
        self,
        stage: str | None = None,
        *,
        world_id: str | None = None,
        branch_ids: list[str] | None = None,
    ) -> list[dict[str, Any]]:
        """Aggregated LLM-call metering, grouped by (stage_tag, model): call count, token sums,
        avg latency (docs/07, D-14). Optionally scoped to one `stage`, one world, and/or some
        branches (D-66 — a campaign's usage is its branch's). The engine EXPOSES metering
        — it never bills/caps. Empty table → []."""
        ...

    async def forget_llm_responses(self, older_than_days: int) -> int:
        """Drop what models answered in calls older than this, keeping each call's counts, so
        usage still adds up (D-143). Returns how many."""
        ...

    async def recent_llm_calls(
        self,
        *,
        stage: str | None = None,
        world_id: str | None = None,
        branch_ids: list[str] | None = None,
        limit: int = 20,
    ) -> list[dict[str, Any]]:
        """The most recent metered calls, newest first, with each structured call's stored
        response (D-66)."""
        ...

    # --- branching (docs/03): markers, fork-from-any-commit, lineage ---

    async def get_branch(self, branch_id: str) -> BranchInfo | None: ...

    async def get_branch_by_name(self, world_id: str, name: str) -> BranchInfo | None: ...

    async def list_branches(self, world_id: str) -> list[BranchInfo]: ...

    async def create_marker(self, world_id: str, name: str, branch_id: str) -> Marker:
        """Name a branch's current head (docs/03) and snapshot it as a fork root."""
        ...

    async def verify_world(self, world_id: str) -> LogCheck:
        """Recompute the world's commit hashes from its stored events (D-138). ValueError for an
        unknown world."""
        ...

    async def list_markers(self, world_id: str) -> list[Marker]: ...

    async def resolve_ref(self, world_id: str, ref: str) -> str:
        """A marker name, a commit_id, or a unique commit-id prefix (6+ characters) → a commit_id.
        Markers win on collision; an ambiguous prefix raises KeyError, like an unknown ref."""
        ...

    async def delete_world(self, world_id: str) -> dict[str, int]:
        """Remove a world and everything it holds, for good (D-99, a privacy wipe, not an event):
        its campaigns, branches, commits, events, projections, memories, markers, snapshots,
        outbox rows, session tokens, its players' notes for it, and the model calls metered for
        it (they hold prompts and responses). Embeddings nothing else uses go too. One
        transaction. Returns what was removed, per kind; raises KeyError for an unknown world."""
        ...

    async def delete_branch(
        self, branch_id: str, *, only_campaign: str | None = None
    ) -> dict[str, int]:
        """Remove one branch (D-99): its campaigns (and their tokens and PC bindings), its
        projections, memories and metered calls, and the commits only it reaches — history it
        shares with another branch stays. `main` can't be removed (remove the world instead):
        ValueError. With `only_campaign`, also ValueError if any other campaign plays on it (a
        campaign removal, checked under the same lock). KeyError for an unknown branch."""
        ...

    async def fork_branch(self, world_id: str, from_ref: str, name: str) -> Branch:
        """Branch from any commit: a new ref + copy-on-fork projections materialized
        at `from_ref`, sharing history up to that point (docs/03)."""
        ...

    async def lineage(self, branch_id: str, limit: int = 50) -> list[LineageEntry]:
        """A branch's commit lineage head→genesis — the `uro log` view."""
        ...

    async def commit_detail(self, world_id: str, commit_id: str) -> BundleCommit | None:
        """One commit's metadata + its ordered events, world-scoped (BE-4). None if the commit is
        not in this world. Raw events — operator-only at the API edge (D-45)."""
        ...

    async def branch_events(
        self,
        branch_id: str,
        *,
        event_type: str | None = None,
        entity_ref: str | None = None,
        caused_by: str | None = None,
        limit: int = 50,
    ) -> list[BundleEvent]:
        """Raw events along a branch's lineage (head→genesis), optionally filtered by event_type /
        an entity_ref / caused_by kind (BE-4). The omniscient event stream — operator-only at the
        edge (D-45). Bounded by `limit`."""
        ...

    async def export_world(self, world_id: str) -> WorldBundle:
        """The whole world as a portable, SELF-CONSISTENT hash-chained bundle (docs/08): every
        commit + its events, all branches/markers, plus the shared embedding + memory rows. Carries
        the omniscient log — operator-only at the API edge (D-45)."""
        ...

    async def import_world(self, bundle: WorldBundle) -> World:
        """Verify a bundle's hash chain (`ExportError` if altered in transit, BEFORE any write),
        then instantiate it as a FRESH world — ids remapped, projections rebuilt by replay, the
        semantic-memory cache re-inserted. A structural write — operator-only at the edge (D-44)."""
        ...
