"""PostgreSQL EventStore adapter (docs/07, D-13, D-18).

asyncpg + hand-written SQL, no ORM. Implements the EventStore port. Lives in the
adapters ring — the core never imports this module (import-linter, docs/14).
"""

from __future__ import annotations

import hashlib
import json
from collections.abc import Awaitable, Callable
from pathlib import Path
from typing import Any, cast

import asyncpg

from uro_core.adapters.crypto import clean_secret, decrypt_secret, encrypt_secret
from uro_core.adapters.postgres.projector import (
    _SNAPSHOT_TABLES,
    SNAPSHOT_VERSION,
    apply_event,
    apply_raw,
    restore_snapshot,
    snapshot_state,
)
from uro_core.domain.events import (
    BeatResolvedPayload,
    CausedBy,
    DomainEvent,
    actor_created,
    adaptation_applied,
    campaign_ended,
    campaign_started,
    gear_item,
    history_cause,
    item_created,
    pc_bound,
    pc_released,
    sheet_updated,
    time_advanced,
    world_genesis,
)
from uro_core.domain.extraction_policy import ExtractionPolicy
from uro_core.domain.hashing import HASH_VERSION, compute_commit_hash
from uro_core.domain.ids import new_id
from uro_core.domain.provenance import check_provenance, provenance_problem
from uro_core.errors import ExportError, StaleStateError
from uro_core.export import (
    BundleBranch,
    BundleCommit,
    BundleEmbedding,
    BundleEvent,
    BundleMarker,
    BundleMemory,
    WorldBundle,
    chain_hashes,
    stamp_chain,
    to_domain_event,
    verify_bundle,
)
from uro_core.metering import LLMCall
from uro_core.pipeline.prompts import template_problem
from uro_core.ports.model_registry import ModelConnection, ProviderCredential, RoleBinding
from uro_core.ports.outbox import OutboxMessage
from uro_core.ports.tokens import TokenInfo
from uro_core.timeline.beats import BEAT_RECORD_EVENTS, BeatRecord, beat_records
from uro_core.timeline.models import (
    FORK_TIME_SKIP,
    ActorView,
    BeliefView,
    Branch,
    BranchInfo,
    Campaign,
    ClaimView,
    Commit,
    EdgeView,
    FactionView,
    LineageEntry,
    LogCheck,
    Marker,
    MemoryHit,
    ParticipantNote,
    PlaceView,
    RulesetPin,
    ThreadView,
    World,
)

# Full projection state is serialized every this-many commits (docs/03: N≈50) and
# always at markers. Materialization restores the nearest ancestor snapshot then
# replays forward, so this only trades snapshot storage for replay length — never
# correctness. Instance-overridable so tests can exercise the snapshot path cheaply.
SNAPSHOT_EVERY = 50


def _check_sections(sections: list[str]) -> None:
    for s in sections:
        if s not in _SNAPSHOT_TABLES:
            raise ValueError(f"unknown section {s!r}; known: {sorted(_SNAPSHOT_TABLES)}")


# Per-section PRIMARY KEY columns — how diff_branches matches "the same row" across two branches
# (docs/18 B5). A subset of each section's _SNAPSHOT_TABLES columns.
_SECTION_KEYS: dict[str, tuple[str, ...]] = {
    "actors": ("actor_id",),
    "claims": ("claim_id",),
    "beliefs": ("actor_id", "claim_id"),
    "places": ("place_id",),
    "pcs": ("campaign_id", "actor_id"),
    "sheets": ("actor_id",),
    "items": ("item_id",),
    "factions": ("faction_id",),
    "edges": ("src", "rel_type", "dst"),
    "threads": ("thread_id",),
    "counters": ("scope_ref", "key"),
}

# Fail-closed (docs/18 holistic review): query_across validates a section against _SNAPSHOT_TABLES,
# but diff_branches indexes _SECTION_KEYS after defaulting to the full _SNAPSHOT_TABLES catalog — so
# a future projection added to one dict but not the other would make diff KeyError instead of
# raising typo-loud. Keep them in lockstep at import: adding a projection forces adding its PK here.
assert set(_SECTION_KEYS) == set(_SNAPSHOT_TABLES), (
    "_SECTION_KEYS (diff PKs) and _SNAPSHOT_TABLES (fork/query catalog) drifted: "
    f"{set(_SECTION_KEYS) ^ set(_SNAPSHOT_TABLES)}"
)


# The campaign RNG seed (G-3) is stored in a signed BIGINT column; reject out-of-range values with a
# clean ValueError (→ CLI error / REST 400) instead of a raw asyncpg OverflowError at the INSERT.
_INT64_MIN, _INT64_MAX = -(2**63), 2**63 - 1


def _check_seed(seed: int) -> None:
    if not (_INT64_MIN <= seed <= _INT64_MAX):
        raise ValueError(f"seed {seed} out of range (must fit a signed 64-bit integer)")


def _vector_literal(vector: list[float]) -> str:
    """pgvector text form: '[0.1,0.2,...]' — passed as text and cast ::vector in SQL."""
    return "[" + ",".join(f"{x:.6f}" for x in vector) + "]"


_MIGRATIONS_DIR = Path(__file__).parent / "migrations"

# Shared prefix: a branch row plus its head commit's depth (BranchInfo).
_BRANCH_SELECT = (
    "SELECT b.branch_id, b.world_id, b.name, b.head_commit, b.forked_from, "
    "       c.depth AS head_depth "
    "FROM branches b JOIN commits c ON c.commit_id = b.head_commit "
)


def _lineage_entry(
    commit_id: str, depth: int, events: list[asyncpg.Record], markers: list[str]
) -> LineageEntry:
    """Fold one commit's events (seq-ordered) into a log line: the beat's intent if it
    is a beat, else a digest of its event types."""
    event_types = [e["event_type"] for e in events]
    summary = next(
        (e["payload"].get("intent_text", "") for e in events if e["event_type"] == "BeatResolved"),
        "",
    )
    if not summary:
        summary = ", ".join(event_types) if event_types else "(empty)"
    return LineageEntry(
        commit_id=commit_id,
        depth=depth,
        event_types=event_types,
        summary=summary,
        markers=markers,
    )


def _bundle_event(row: asyncpg.Record) -> BundleEvent:
    """One events-table row → the BundleEvent transport shape (BE-4 / export share it)."""
    return BundleEvent(
        event_id=row["event_id"],
        seq=row["seq"],
        event_type=row["event_type"],
        entity_refs=list(row["entity_refs"]),
        world_time=row["world_time"],
        caused_by=row["caused_by"],
        payload=row["payload"],
    )


async def _init_conn(conn: asyncpg.Connection) -> None:
    # asyncpg does not encode dict <-> jsonb automatically; register a codec.
    await conn.set_type_codec("jsonb", encoder=json.dumps, decoder=json.loads, schema="pg_catalog")


async def _outbox_row(
    conn: asyncpg.Connection, world_id: str, branch_id: str, commit_id: str
) -> None:
    """Queue a commit for publication (D-57) — called inside the commit's own transaction."""
    await conn.execute(
        "INSERT INTO outbox (world_id, branch_id, commit_id) VALUES ($1, $2, $3)",
        world_id,
        branch_id,
        commit_id,
    )


# how far back `recent_claims` looks: a few beats' worth of commits (a beat can be followed by a
# reaction or a time-skip commit of its own)
_RECENT_COMMITS = 40


# Columns a branch diff doesn't compare (D-102): a thread's counts move on every beat played, so
# comparing them would report every live thread of two siblings as changed. The row still shows.
_DIFF_IGNORED: dict[str, tuple[str, ...]] = {"threads": ("developments", "beats_live")}

# D-99: a set of branch heads' whole ancestry (one row per commit).
_ANCESTRY = (
    "(WITH RECURSIVE chain AS (SELECT c.commit_id, c.parent_id FROM commits c "
    "WHERE c.commit_id IN ({heads}) UNION SELECT p.commit_id, p.parent_id FROM commits p "
    "JOIN chain ch ON p.commit_id = ch.parent_id) SELECT commit_id FROM chain)"
)
# only the vectors the removed memories used, and only if nothing else does (review: a sweep of
# the whole table could race another world's write of the same vector)
_ORPHAN_EMBEDDINGS = (
    "DELETE FROM embeddings e WHERE e.content_hash = ANY($1::text[]) AND NOT EXISTS "
    "(SELECT 1 FROM memory_index m WHERE m.content_hash = e.content_hash)"
)


# A world with what its WorldGenesis says about it (D-104): the genesis is the world's first commit.
_WORLD_SELECT = (
    "SELECT w.world_id, w.name, b.branch_id AS main_branch_id, g.payload AS genesis "
    "FROM worlds w JOIN branches b ON b.world_id = w.world_id AND b.name = 'main' "
    "LEFT JOIN LATERAL (SELECT e.payload FROM commits c JOIN events e ON e.commit_id = c.commit_id "
    "  WHERE c.world_id = w.world_id AND c.parent_id IS NULL AND e.event_type = 'WorldGenesis' "
    "  LIMIT 1) g ON TRUE "
)


def _world(row: dict[str, Any], genesis: dict[str, Any] | None) -> World:
    payload = genesis or {}
    return World(
        world_id=row["world_id"],
        name=row["name"],
        main_branch_id=row["main_branch_id"],
        description=payload.get("description") or "",
        tone=list(payload.get("tone") or []),
        content=dict(payload["content"]) if payload.get("content") else None,
        ruleset_id=payload.get("ruleset_id") or "",
        ruleset_config=dict(payload.get("ruleset_config") or {}),
    )


async def _character_frozen(
    conn: asyncpg.Connection, branch_id: str, actor_id: str, *, renames: bool = False
) -> str | None:
    rows = await conn.fetch(
        """
        WITH RECURSIVE chain AS (
            SELECT c.commit_id, c.parent_id, c.depth
            FROM branches b JOIN commits c ON c.commit_id = b.head_commit
            WHERE b.branch_id = $1
            UNION ALL
            SELECT c.commit_id, c.parent_id, c.depth
            FROM chain JOIN LATERAL (
                SELECT * FROM commits WHERE commit_id = chain.parent_id OFFSET 0
            ) c ON true
        )
        SELECT e.event_type, e.payload->>'actor_id' AS actor, ch.depth, e.seq
        FROM events e JOIN chain ch ON e.commit_id = ch.commit_id
        WHERE e.event_type IN ('PCBound', 'BeatResolved', 'SheetUpdated', 'ActorCreated')
        ORDER BY ch.depth, e.seq
        """,
        branch_id,
    )
    bound = None
    for r in rows:
        if r["event_type"] == "PCBound" and r["actor"] == actor_id:
            bound = (r["depth"], r["seq"])
    if bound is None:
        return "not a player character on this branch"
    for r in rows:
        if r["event_type"] == "BeatResolved" and (r["depth"], r["seq"]) > bound:
            return "the story has started: after the first turn only play changes a character"
        if r["event_type"] == "SheetUpdated" and r["actor"] == actor_id and r["depth"] < bound[0]:
            return "an adopted character keeps the sheet it already had"
    # Only a character its own binding created may be renamed: an adopted actor's name is the
    # story's, and a rename would rewrite every past mention (D-112 review)
    created_here = any(
        r["event_type"] == "ActorCreated" and r["actor"] == actor_id and r["depth"] == bound[0]
        for r in rows
    )
    if renames and not created_here:
        return "an adopted character keeps its name and what it holds"
    return None


def check_suggested_characters(
    characters: list[dict[str, Any]],
    ruleset_id: str = "",
    ruleset_version: str = "",
    ruleset_config: dict[str, Any] | None = None,
) -> None:
    """Every suggested character (D-113) has a unique id and a name, and its spec builds under
    the world's ruleset with the world's settings; else a ValueError naming it."""
    from uro_core.rulesets import registry
    from uro_core.rulesets.base import CharSpec, CharSpecError, build_character
    from uro_core.rulesets.rng import Rng

    ruleset = registry.resolve(ruleset_id, ruleset_version, ruleset_config)
    seen: set[str] = set()
    for c in characters:
        cid, name = c.get("id"), c.get("name")
        if not isinstance(cid, str) or not cid or cid in seen:
            raise ValueError(f"suggested character {cid!r}: a unique, non-empty id")
        seen.add(cid)
        if not isinstance(name, str) or not name.strip():
            raise ValueError(f"suggested character {cid!r}: a name")
        try:
            build_character(ruleset, CharSpec(data=c.get("spec") or {}), Rng(0))
        except CharSpecError as exc:
            raise ValueError(
                f"suggested character {cid!r}: its spec doesn't build under {ruleset.id}: {exc}"
            ) from exc


async def _open_encounters(
    conn: asyncpg.Connection, branch_id: str
) -> list[tuple[dict[str, Any], list[dict[str, Any]]]]:
    rows = await conn.fetch(
        """
        WITH RECURSIVE chain AS (
            SELECT c.commit_id, c.parent_id, c.depth
            FROM branches b JOIN commits c ON c.commit_id = b.head_commit
            WHERE b.branch_id = $1
            UNION ALL
            SELECT c.commit_id, c.parent_id, c.depth
            FROM chain JOIN LATERAL (
                SELECT * FROM commits WHERE commit_id = chain.parent_id OFFSET 0
            ) c ON true
        )
        SELECT e.event_type, e.payload FROM events e JOIN chain ch ON e.commit_id = ch.commit_id
        WHERE e.event_type IN
            ('EncounterStarted', 'EncounterTurnTaken', 'EncounterJoined', 'EncounterEnded')
        ORDER BY ch.depth, e.seq
        """,
        branch_id,
    )
    open_: dict[str, tuple[dict[str, Any], list[dict[str, Any]]]] = {}
    for r in rows:
        p = r["payload"]
        eid = p.get("encounter_id")
        if r["event_type"] == "EncounterStarted" and p.get("interactive"):
            open_[eid] = (p, [])
        elif eid not in open_:
            continue
        elif r["event_type"] in ("EncounterTurnTaken", "EncounterJoined"):
            open_[eid][1].append(p)  # one ordered log: a join replays in its place (D-114)
        elif r["event_type"] == "EncounterEnded":
            del open_[eid]
    return list(open_.values())


# Every walk back through a branch's history steps with
# `chain JOIN LATERAL (SELECT * FROM commits WHERE commit_id = chain.parent_id OFFSET 0) c ON true`.
# Written as a plain join, Postgres reads the whole commits table at each step once a story is a few
# hundred turns long (it guesses the walk is wide); this form can only look the parent up. A turn at
# 1,500 commits went from about 550 ms of overhead to about 85 (2026-12-31, stub models).
_INSERT_COMMIT = (
    "INSERT INTO commits (commit_id, world_id, parent_id, commit_hash, hash_version, depth) "
    "VALUES ($1, $2, $3, $4, $5, $6)"
)


async def _lock_branch(conn: asyncpg.Connection, branch_id: str) -> str | None:
    """Hold a branch against other writers until the transaction ends; returns its head commit.
    Whatever a commit depends on is read after this, never before."""
    row = await conn.fetchrow(
        "SELECT head_commit FROM branches WHERE branch_id = $1 FOR UPDATE", branch_id
    )
    if row is None:
        raise KeyError(f"unknown branch {branch_id!r}")
    return cast("str | None", row["head_commit"])


class PostgresEventStore:
    def __init__(self, dsn: str) -> None:
        self._dsn = dsn
        self._pool: asyncpg.Pool | None = None
        self._snapshot_every = SNAPSHOT_EVERY

    # --- lifecycle ---

    async def connect(self) -> None:
        self._pool = await asyncpg.create_pool(self._dsn, init=_init_conn)

    async def close(self) -> None:
        if self._pool is not None:
            await self._pool.close()
            self._pool = None

    @property
    def dsn(self) -> str:
        return self._dsn

    @property
    def pool(self) -> asyncpg.Pool:
        if self._pool is None:
            raise RuntimeError("store not connected; call connect() first")
        return self._pool

    async def pending_migrations(self) -> list[str]:
        """The numbered migrations this code ships that the database hasn't applied, in order
        (all of them on a database never migrated). `uro serve` refuses to start while any are
        pending: code that writes a column a migration adds otherwise fails at the first write
        (found 2026-11-08: `column "provenance" does not exist` from a branch's 028)."""
        async with self.pool.acquire() as conn:
            exists = await conn.fetchval("SELECT to_regclass('schema_migrations') IS NOT NULL")
            done = (
                {r["version"] for r in await conn.fetch("SELECT version FROM schema_migrations")}
                if exists
                else set()
            )
        return [p.stem for p in sorted(_MIGRATIONS_DIR.glob("*.sql")) if p.stem not in done]

    async def migrate(self) -> list[str]:
        """Apply pending numbered SQL migrations in order. Returns the ones applied."""
        applied: list[str] = []
        async with self.pool.acquire() as conn:
            await conn.execute(
                "CREATE TABLE IF NOT EXISTS schema_migrations "
                "(version TEXT PRIMARY KEY, applied_at TIMESTAMPTZ NOT NULL DEFAULT now())"
            )
            done = {r["version"] for r in await conn.fetch("SELECT version FROM schema_migrations")}
            for path in sorted(_MIGRATIONS_DIR.glob("*.sql")):
                version = path.stem
                if version in done:
                    continue
                async with conn.transaction():
                    await conn.execute(path.read_text())
                    await conn.execute(
                        "INSERT INTO schema_migrations (version) VALUES ($1)", version
                    )
                applied.append(version)
        return applied

    # --- worlds & campaigns ---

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
        """Create a world + its `main` branch. The genesis commit is `WorldGenesis` (carrying the
        pack's tone + prompt overrides + Reaction-Layer rule pack, docs/09, 17) plus any
        `extra_events` — world-pack import passes the authored seed events (emitter S) so authored
        geography/actors/factions exist as state before any History seeding."""
        if rule_pack:
            # Validate the Reaction-Layer pack LOUDLY at creation (gap-report Hollowloop G-6): a bad
            # pack must not persist and then die silently at the first beat (react()/agenda_tick
            # swallow load errors as a warning, disabling the whole pack). Fail here instead.
            from uro_core.worldpack.rules import check_rule_pack

            # raises on a bad version / unknown trigger / malformed action / an id used twice
            check_rule_pack(rule_pack)
        if pacing:  # a bad `[pacing]` fails here too, not at the first beat (D-95)
            from uro_core.pipeline.pacing import settings_from

            settings_from(pacing)
        for template, source in (prompt_overrides or {}).items():
            bad = template_problem(template, source)
            if bad is not None:
                raise ValueError(bad)
        if ruleset_id or ruleset_config:
            # Same rule for the ruleset (D-62): an unknown id or a bad `[ruleset.config]` fails
            # here, not at the first campaign or beat.
            from uro_core.rulesets import registry

            try:
                registry.resolve(ruleset_id, ruleset_version, ruleset_config)
            except KeyError as exc:
                raise ValueError(str(exc.args[0])) from exc
        if characters:  # D-113: every suggested character builds under the world's ruleset
            check_suggested_characters(characters, ruleset_id, ruleset_version, ruleset_config)
        genesis = [
            world_genesis(
                name,
                tone=tone,
                prompt_overrides=prompt_overrides,
                ruleset_id=ruleset_id,
                ruleset_version=ruleset_version,
                ruleset_config=ruleset_config,
                rule_pack=rule_pack,
                clock=clock,
                pacing=pacing,
                starting_gear=starting_gear,
                description=description,
                content=content,
                manifest=manifest,
                characters=characters,
            ),
            *(extra_events or []),
        ]
        async with self.pool.acquire() as conn, conn.transaction():
            world_id = new_id()
            await conn.execute(
                "INSERT INTO worlds (world_id, name) VALUES ($1, $2)", world_id, name
            )
            commit_id = new_id()
            commit_hash = compute_commit_hash(None, genesis)
            await conn.execute(
                _INSERT_COMMIT,
                commit_id,
                world_id,
                None,
                commit_hash,
                HASH_VERSION,
                0,
            )
            await self._insert_events(conn, commit_id, genesis)
            branch_id = new_id()
            await conn.execute(
                "INSERT INTO branches (branch_id, world_id, name, head_commit) "
                "VALUES ($1, $2, 'main', $3)",
                branch_id,
                world_id,
                commit_id,
            )
            # Project the seed events into the new main branch (genesis itself is a no-op).
            for event in genesis:
                await apply_event(conn, branch_id, event)
            await _outbox_row(conn, world_id, branch_id, commit_id)  # D-57, same transaction
            return _world(
                {"world_id": world_id, "name": name, "main_branch_id": branch_id},
                genesis[0].payload,
            )

    # --- the transactional outbox (D-57, docs/07) ---

    async def outbox_pending(self) -> int:
        async with self.pool.acquire() as conn:
            return int(
                await conn.fetchval("SELECT count(*) FROM outbox WHERE published_at IS NULL")
            )

    async def outbox_commit(self, commit_id: str) -> tuple[str, str] | None:
        """(world_id, branch_id) of a commit this database made, from its outbox row — None if it
        never made one (D-67: a live commit feed checks a message against this before trusting
        it)."""
        async with self.pool.acquire() as conn:
            row = await conn.fetchrow(
                "SELECT world_id, branch_id FROM outbox WHERE commit_id = $1", commit_id
            )
        return (row["world_id"], row["branch_id"]) if row else None

    async def drain_outbox(
        self, deliver: Callable[[OutboxMessage], Awaitable[None]], *, limit: int = 100
    ) -> int:
        """Claim up to `limit` pending rows in `seq` order — `SKIP LOCKED`, so concurrent relays
        never publish the same row twice — deliver each with its events, then stamp them
        published, all in ONE transaction: a `deliver` failure rolls the batch back to pending
        (at-least-once). Order: one branch's commits are serialized, so a SINGLE relay publishes
        each branch in commit order; there is no global order across branches (`seq` is allocated
        at insert, not at commit), and several relays may interleave even one branch."""
        async with self.pool.acquire() as conn, conn.transaction():
            rows = await conn.fetch(
                "SELECT o.seq, o.world_id, o.branch_id, o.commit_id, c.parent_id, c.depth "
                "FROM outbox o JOIN commits c USING (commit_id) WHERE o.published_at IS NULL "
                "ORDER BY o.seq LIMIT $1 FOR UPDATE OF o SKIP LOCKED",
                limit,
            )
            for r in rows:
                events = await conn.fetch(
                    "SELECT event_id, event_type, entity_refs, world_time, caused_by, payload "
                    "FROM events WHERE commit_id = $1 ORDER BY seq",
                    r["commit_id"],
                )
                await deliver(
                    OutboxMessage(
                        seq=r["seq"],
                        world_id=r["world_id"],
                        branch_id=r["branch_id"],
                        commit_id=r["commit_id"],
                        parent_id=r["parent_id"],
                        depth=r["depth"],
                        events=[dict(e) for e in events],
                    )
                )
            if rows:
                await conn.execute(
                    "UPDATE outbox SET published_at = now() WHERE seq = ANY($1::bigint[])",
                    [r["seq"] for r in rows],
                )
            return len(rows)

    # --- export / import: a portable, hash-chain-verified world bundle (docs/03, 07, 08) ---

    async def export_world(self, world_id: str) -> WorldBundle:
        """Serialize a world's whole log — commits (with events), branches, markers — into a
        bundle stamped with a self-consistent hash chain (verifiable on import)."""
        # One transaction so a concurrent append_beat can't yield a torn bundle (a new commit
        # read without its events, or events without the branch head that points at them).
        async with self.pool.acquire() as conn, conn.transaction():
            world = await conn.fetchrow("SELECT name FROM worlds WHERE world_id = $1", world_id)
            if world is None:
                raise ValueError(f"no such world: {world_id}")
            commit_rows = await conn.fetch(
                "SELECT commit_id, parent_id, depth FROM commits "
                "WHERE world_id = $1 ORDER BY depth ASC",
                world_id,
            )
            commits: list[BundleCommit] = []
            for c in commit_rows:
                event_rows = await conn.fetch(
                    "SELECT event_id, seq, event_type, entity_refs, world_time, caused_by, payload "
                    "FROM events WHERE commit_id = $1 ORDER BY seq ASC",
                    c["commit_id"],
                )
                commits.append(
                    BundleCommit(
                        commit_id=c["commit_id"],
                        parent_id=c["parent_id"],
                        depth=c["depth"],
                        events=[
                            BundleEvent(
                                event_id=e["event_id"],
                                seq=e["seq"],
                                event_type=e["event_type"],
                                entity_refs=list(e["entity_refs"]),
                                world_time=e["world_time"],
                                caused_by=e["caused_by"],
                                payload=e["payload"],
                            )
                            for e in event_rows
                        ],
                    )
                )
            branch_rows = await conn.fetch(
                "SELECT branch_id, name, head_commit, forked_from FROM branches "
                "WHERE world_id = $1",
                world_id,
            )
            marker_rows = await conn.fetch(
                "SELECT marker_id, name, commit_id FROM markers WHERE world_id = $1", world_id
            )
            # Carry the semantic-memory cache so recall survives an import (symmetric with fork).
            branch_ids = [b["branch_id"] for b in branch_rows]
            memory_rows = await conn.fetch(
                "SELECT branch_id, commit_id, content_hash, kind, text, entity_refs "
                "FROM memory_index WHERE branch_id = ANY($1::text[])",
                branch_ids,
            )
            hashes = list({r["content_hash"] for r in memory_rows})
            emb_rows = (
                await conn.fetch(
                    "SELECT content_hash, vector::text AS vector FROM embeddings "
                    "WHERE content_hash = ANY($1::text[])",
                    hashes,
                )
                if hashes
                else []
            )
        bundle = WorldBundle(
            world_name=world["name"],
            commits=commits,
            branches=[BundleBranch(**dict(b)) for b in branch_rows],
            markers=[BundleMarker(**dict(m)) for m in marker_rows],
            embeddings=[BundleEmbedding(**dict(e)) for e in emb_rows],
            memory=[BundleMemory(**dict(m)) for m in memory_rows],
        )
        stamp_chain(bundle)  # self-consistent chain over the exported events
        return bundle

    async def verify_world(self, world_id: str) -> LogCheck:
        """Recompute every commit's hash from its stored events and its parent's stored hash
        (D-138). Commits made before then can't be recomputed: counted, not judged."""
        check = LogCheck()
        async with self.pool.acquire() as conn, conn.transaction():
            if await conn.fetchval("SELECT 1 FROM worlds WHERE world_id = $1", world_id) is None:
                raise ValueError(f"no such world: {world_id}")
            commits = await conn.fetch(
                "SELECT c.commit_id, c.commit_hash, c.hash_version, p.commit_hash AS parent_hash "
                "FROM commits c LEFT JOIN commits p ON p.commit_id = c.parent_id "
                "WHERE c.world_id = $1 ORDER BY c.depth, c.commit_id",
                world_id,
            )
            for c in commits:
                if c["hash_version"] < HASH_VERSION:
                    check.unverifiable += 1
                    continue
                rows = await conn.fetch(
                    "SELECT event_id, seq, event_type, entity_refs, world_time, caused_by, payload "
                    "FROM events WHERE commit_id = $1 ORDER BY seq ASC",
                    c["commit_id"],
                )
                events = [to_domain_event(_bundle_event(e)) for e in rows]
                if compute_commit_hash(c["parent_hash"], events) == c["commit_hash"]:
                    check.verified += 1
                else:
                    check.altered.append(c["commit_id"])
        return check

    async def import_world(self, bundle: WorldBundle) -> World:
        """Verify a bundle's hash chain, then instantiate it as a FRESH world (structural ids
        remapped so a same-store re-import is collision-safe). Projections are rebuilt by replay and
        the semantic-memory cache is re-inserted from the bundle (replay can't rebuild it) — so the
        world is immediately queryable, has long-range recall, and is continuable."""
        verify_bundle(bundle)  # ExportError if altered in transit
        for c in bundle.commits:  # import writes events directly, so it checks them too (D-89)
            for e in c.events:
                problem = provenance_problem(e.event_type, e.caused_by.get("kind"), e.payload)
                if problem is not None:
                    raise ExportError(f"bundle refused: {problem}")
                if e.event_type == "WorldGenesis":  # checked like create_world does (D-95 review)
                    for name, source in (e.payload.get("prompt_overrides") or {}).items():
                        bad = template_problem(name, source)
                        if bad is not None:
                            raise ExportError(f"bundle refused: {bad}")
                    from uro_core.pipeline.pacing import settings_from

                    try:
                        settings_from(e.payload.get("pacing") or {})
                    except ValueError as exc:
                        raise ExportError(
                            f"bundle refused: its [pacing] is invalid: {exc}"
                        ) from exc
        commit_map = {c.commit_id: new_id() for c in bundle.commits}
        remapped = [
            BundleCommit(
                commit_id=commit_map[c.commit_id],
                parent_id=commit_map[c.parent_id] if c.parent_id else None,
                depth=c.depth,
                events=[
                    BundleEvent(
                        event_id=new_id(),
                        seq=e.seq,
                        event_type=e.event_type,
                        entity_refs=e.entity_refs,
                        world_time=e.world_time,
                        caused_by=e.caused_by,
                        payload=e.payload,
                    )
                    for e in c.events
                ],
            )
            for c in bundle.commits
        ]
        hashes = chain_hashes(remapped)  # fresh, valid chain for the new world
        async with self.pool.acquire() as conn, conn.transaction():
            world_id = new_id()
            await conn.execute(
                "INSERT INTO worlds (world_id, name) VALUES ($1, $2)", world_id, bundle.world_name
            )
            for c in sorted(remapped, key=lambda c: c.depth):
                await conn.execute(
                    _INSERT_COMMIT,
                    c.commit_id,
                    world_id,
                    c.parent_id,
                    hashes[c.commit_id],
                    HASH_VERSION,
                    c.depth,
                )
                for e in c.events:
                    await conn.execute(
                        "INSERT INTO events (event_id, commit_id, seq, event_type, entity_refs, "
                        "world_time, caused_by, payload) VALUES ($1, $2, $3, $4, $5, $6, $7, $8)",
                        e.event_id,
                        c.commit_id,
                        e.seq,
                        e.event_type,
                        e.entity_refs,
                        e.world_time,
                        e.caused_by,
                        e.payload,
                    )
            branch_map: dict[str, str] = {}
            for b in bundle.branches:
                branch_map[b.branch_id] = new_id()
                await conn.execute(
                    "INSERT INTO branches (branch_id, world_id, name, head_commit, forked_from) "
                    "VALUES ($1, $2, $3, $4, $5)",
                    branch_map[b.branch_id],
                    world_id,
                    b.name,
                    commit_map.get(b.head_commit) if b.head_commit else None,
                    commit_map.get(b.forked_from) if b.forked_from else None,
                )
            for m in bundle.markers:
                await conn.execute(
                    "INSERT INTO markers (marker_id, world_id, name, commit_id) "
                    "VALUES ($1, $2, $3, $4)",
                    new_id(),
                    world_id,
                    m.name,
                    commit_map[m.commit_id],
                )
            for b in bundle.branches:  # rebuild each branch's projections by replay
                if b.head_commit:
                    ancestry = await self._ancestry(conn, commit_map[b.head_commit])
                    await self._materialize_into(conn, branch_map[b.branch_id], ancestry)
            # Re-insert the semantic-memory cache (replay can't rebuild it — it needs the embedder).
            # Embeddings are content-hash-shared; membership rows carry the branch/commit remap.
            for emb in bundle.embeddings:
                await conn.execute(
                    "INSERT INTO embeddings (content_hash, vector) VALUES ($1, $2::vector) "
                    "ON CONFLICT (content_hash) DO NOTHING",
                    emb.content_hash,
                    emb.vector,
                )
            for mem in bundle.memory:
                await conn.execute(
                    "INSERT INTO memory_index "
                    "(memory_id, branch_id, content_hash, kind, text, entity_refs, commit_id) "
                    "VALUES ($1, $2, $3, $4, $5, $6, $7)",
                    new_id(),
                    branch_map[mem.branch_id],
                    mem.content_hash,
                    mem.kind,
                    mem.text,
                    mem.entity_refs,
                    commit_map[mem.commit_id],
                )
            main = next((b for b in bundle.branches if b.name == "main"), bundle.branches[0])
            genesis = next(
                (
                    e.payload
                    for c in bundle.commits
                    for e in c.events
                    if e.event_type == "WorldGenesis"
                ),
                {},
            )
            return _world(
                {
                    "world_id": world_id,
                    "name": bundle.world_name,
                    "main_branch_id": branch_map[main.branch_id],
                },
                genesis,
            )

    async def get_world_by_name(self, name: str) -> World | None:
        async with self.pool.acquire() as conn:
            row = await conn.fetchrow(
                _WORLD_SELECT + "WHERE w.name = $1",
                name,
            )
        return _world(dict(row), row["genesis"]) if row else None

    async def create_campaign(self, world_id: str, branch_id: str, *, seed: int = 0) -> Campaign:
        _check_seed(seed)  # G-3: uniform with start_campaign — this entry point can pin a seed too
        campaign_id = new_id()
        async with self.pool.acquire() as conn:
            await conn.execute(
                "INSERT INTO campaigns (campaign_id, world_id, branch_id, seed) "
                "VALUES ($1, $2, $3, $4)",
                campaign_id,
                world_id,
                branch_id,
                seed,
            )
        return Campaign(campaign_id=campaign_id, world_id=world_id, branch_id=branch_id, seed=seed)

    async def get_campaign(self, campaign_id: str) -> Campaign | None:
        async with self.pool.acquire() as conn:
            row = await conn.fetchrow(
                "SELECT campaign_id, world_id, branch_id, ruleset_id, ruleset_version, seed, "
                "ruleset_config, encounters "
                "FROM campaigns WHERE campaign_id = $1",
                campaign_id,
            )
        return Campaign(**dict(row)) if row else None

    # --- campaigns over branches, PC binding, time-skip (docs/02, 03, 12) ---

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
        """Create a campaign on a branch and bind its PC — either ADOPT an existing world
        actor (the meteor 'continue': play the one who caused it) or CREATE a fresh PC.
        Emits CampaignStarted + (ActorCreated if fresh) + PCBound (+ SheetUpdated if a
        ruleset-built `pc_sheet` is supplied) in one commit, so PC-ness and the character
        sheet are event-sourced and reproduced by materialization on any future fork. The
        caller (which holds the ruleset) builds the sheet; the store never interprets it."""
        if (adopt_actor_id is None) == (new_pc_name is None):
            raise ValueError("start_campaign needs exactly one of adopt_actor_id / new_pc_name")
        _check_seed(seed)  # G-3: the RNG seed lands in a BIGINT column — validate before the INSERT
        campaign_id = new_id()
        events: list[DomainEvent] = []
        if adopt_actor_id is not None:
            pc_actor_id = adopt_actor_id
        else:
            pc_actor_id = new_pc_id or new_id()
            events.append(
                actor_created(actor_id=pc_actor_id, name=new_pc_name or "", tier=2, role="pc")
            )
        events.append(
            campaign_started(
                campaign_id=campaign_id,
                branch_id=branch_id,
                party=[pc_actor_id],
                ruleset_id=ruleset_id,
                ruleset_version=ruleset_version,
                seed=seed,
                ruleset_config=ruleset_config,
                encounters=encounters,
            )
        )
        events.append(
            pc_bound(actor_id=pc_actor_id, participant_id=participant_id, campaign_id=campaign_id)
        )
        if pc_sheet is not None:
            events.append(
                sheet_updated(actor_id=pc_actor_id, sheet=pc_sheet, ruleset_id=ruleset_id)
            )
        # Starting equipment (docs/02) — so items exist in play and a lost fight can loot them.
        for entry in starting_items or []:
            name, data, kind = gear_item(entry)
            events.append(
                item_created(
                    item_id=f"i:{new_id()}", name=name, owner_ref=pc_actor_id, data=data, kind=kind
                )
            )
        async with self.pool.acquire() as conn, conn.transaction():
            branch = await conn.fetchrow(  # locked before the checks below, or two could pass them
                "SELECT world_id FROM branches WHERE branch_id = $1 FOR UPDATE", branch_id
            )
            if branch is None or branch["world_id"] != world_id:
                raise KeyError(f"unknown branch {branch_id!r} in world {world_id!r}")
            if adopt_actor_id is not None:
                known = await conn.fetchval(
                    "SELECT 1 FROM proj_actors WHERE branch_id = $1 AND actor_id = $2",
                    branch_id,
                    adopt_actor_id,
                )
                if known is None:
                    raise ValueError(
                        f"cannot adopt unknown actor {adopt_actor_id!r} on this branch"
                    )
                # Adopting an actor that is a live PC of another campaign ON THIS BRANCH would hand
                # that player's character to a second campaign (bind_pc refuses it too, P7-P2). A
                # binding a fork copied in belongs to a campaign on the PARENT branch: on the fork
                # it is history, and adopting it is exactly the meteor test's "continue" leg.
                taken = await conn.fetchval(
                    "SELECT 1 FROM proj_pcs p JOIN campaigns c ON c.campaign_id = p.campaign_id "
                    "WHERE p.branch_id = $1 AND p.actor_id = $2 AND p.active "
                    "AND c.branch_id = $1",
                    branch_id,
                    adopt_actor_id,
                )
                if taken is not None:
                    raise ValueError(
                        f"actor {adopt_actor_id!r} is already an active PC — pick another to adopt"
                    )
            await conn.execute(
                "INSERT INTO campaigns (campaign_id, world_id, branch_id, ruleset_id, "
                "ruleset_version, seed, ruleset_config, encounters) "
                "VALUES ($1, $2, $3, $4, $5, $6, $7, $8)",
                campaign_id,
                world_id,
                branch_id,
                ruleset_id,
                ruleset_version,
                seed,
                ruleset_config,
                encounters,
            )
            await self._append(conn, branch_id, events)
        return Campaign(
            campaign_id=campaign_id,
            world_id=world_id,
            branch_id=branch_id,
            ruleset_id=ruleset_id,
            ruleset_version=ruleset_version,
            seed=seed,
            ruleset_config=ruleset_config,
            encounters=encounters,
        )

    async def end_campaign(
        self, campaign_id: str, marker_name: str, *, outcome: str = ""
    ) -> Marker:
        """End a campaign: release its PCs (they revert to world NPCs) and mark the closing
        commit. Emits CampaignEnded + PCReleased(each active PC) in one commit, then a marker
        + snapshot at that head — the exact fork root a continuation branches from (docs/03)."""
        async with self.pool.acquire() as conn, conn.transaction():
            camp = await conn.fetchrow(
                "SELECT world_id, branch_id FROM campaigns WHERE campaign_id = $1", campaign_id
            )
            if camp is None:
                raise KeyError(f"unknown campaign {campaign_id!r}")
            world_id, branch_id = camp["world_id"], camp["branch_id"]
            await _lock_branch(conn, branch_id)
            pcs = await conn.fetch(
                "SELECT actor_id, participant_id FROM proj_pcs "
                "WHERE branch_id = $1 AND campaign_id = $2 AND active ORDER BY actor_id",
                branch_id,
                campaign_id,
            )
            events: list[DomainEvent] = [
                campaign_ended(campaign_id=campaign_id, outcome=outcome, marker_ref=marker_name)
            ]
            events.extend(
                pc_released(
                    actor_id=r["actor_id"],
                    participant_id=r["participant_id"],
                    campaign_id=campaign_id,
                )
                for r in pcs
            )
            commit = await self._append(conn, branch_id, events)
            marker_id = new_id()
            try:
                await conn.execute(
                    "INSERT INTO markers (marker_id, world_id, name, commit_id) "
                    "VALUES ($1, $2, $3, $4)",
                    marker_id,
                    world_id,
                    marker_name,
                    commit.commit_id,
                )
            except asyncpg.UniqueViolationError as exc:
                raise ValueError(f"marker {marker_name!r} already exists in this world") from exc
            await self._write_snapshot(conn, commit.commit_id, branch_id)
            return Marker(
                marker_id=marker_id,
                world_id=world_id,
                name=marker_name,
                commit_id=commit.commit_id,
            )

    async def time_skip(self, branch_id: str, days: int, *, reason: str = "time-skip") -> Commit:
        """Advance in-fiction time on a branch (the fork's '50 years later'). Deterministic:
        commits TimeAdvanced + an AdaptationApplied HEADER — the PoC does no LLM ripple, so
        this records the skip honestly rather than pretending to regenerate threads (docs/03)."""
        if days <= 0:
            raise ValueError("time-skip days must be positive")
        async with self.pool.acquire() as conn, conn.transaction():
            locked = await conn.fetchval(
                "SELECT world_id FROM branches WHERE branch_id = $1 FOR UPDATE", branch_id
            )
            if locked is None:
                raise KeyError(f"unknown branch {branch_id!r}")
            from_day = await self._current_day(conn, branch_id)
            to_day = from_day + days
            events = [
                time_advanced(
                    from_day=from_day,
                    to_day=to_day,
                    reason=reason,
                    caused_by=history_cause("timeskip"),
                ),
                adaptation_applied(
                    scope="fork-timeskip" if reason == FORK_TIME_SKIP else "timeskip",
                    summary=f"deterministic {days}-day skip; no LLM ripple in the PoC",
                    to_day=to_day,
                    caused_by=history_cause("adaptation"),
                ),
            ]
            return await self._append(conn, branch_id, events)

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
        if days <= 0:
            raise ValueError("days must be positive")
        async with self.pool.acquire() as conn, conn.transaction():
            locked = await conn.fetchval(
                "SELECT world_id FROM branches WHERE branch_id = $1 FOR UPDATE", branch_id
            )
            if locked is None:
                raise KeyError(f"unknown branch {branch_id!r}")
            from_day = await self._current_day(conn, branch_id)
            if based_on_day is not None and from_day != based_on_day:
                return None  # the clock moved since the beat began: don't stack on it
            event = time_advanced(
                from_day=from_day,
                to_day=from_day + days,
                reason=reason,
                evidence=evidence,
                beat_id=beat_id,
                caused_by=caused_by,
            )
            return await self._append(conn, branch_id, [event])

    async def is_pc(self, branch_id: str, actor_id: str) -> bool:
        """Per-branch PC-ness (docs/02): true iff the actor has an ACTIVE binding here."""
        async with self.pool.acquire() as conn:
            found = await conn.fetchval(
                "SELECT 1 FROM proj_pcs WHERE branch_id = $1 AND actor_id = $2 AND active LIMIT 1",
                branch_id,
                actor_id,
            )
        return found is not None

    async def active_pcs(self, branch_id: str) -> list[str]:
        async with self.pool.acquire() as conn:
            rows = await conn.fetch(
                "SELECT DISTINCT actor_id FROM proj_pcs WHERE branch_id = $1 AND active "
                "ORDER BY actor_id",
                branch_id,
            )
        return [r["actor_id"] for r in rows]

    async def campaign_pc(self, campaign_id: str) -> str | None:
        """The (first active) PC actor bound to a campaign — the SOLO fallback (docs/08). In a
        party (OQ-7) the pipeline resolves the ACTING participant's PC via `pc_for_participant`;
        this stays for single-participant play and as the fallback when a submitter is unbound."""
        async with self.pool.acquire() as conn:
            actor_id = await conn.fetchval(
                "SELECT p.actor_id FROM proj_pcs p "
                "JOIN campaigns c ON c.campaign_id = p.campaign_id AND c.branch_id = p.branch_id "
                "WHERE p.campaign_id = $1 AND p.active ORDER BY p.actor_id LIMIT 1",
                campaign_id,
            )
        return str(actor_id) if actor_id is not None else None

    async def pc_for_participant(self, campaign_id: str, participant_id: str) -> str | None:
        """The active PC a SPECIFIC participant drives (docs/08, OQ-7) — proj_pcs keyed on
        participant_id. This is how a party of N each get their own PC: a beat by participant P is
        planned/resolved as P's PC. None if P has no active binding (caller falls back to solo).
        Scoped to the campaign's OWN branch (like campaign_pc) so a fork-copied proj_pcs row on a
        sibling branch can't leak into another branch's resolution (cross-phase review P7-P2)."""
        async with self.pool.acquire() as conn:
            actor_id = await conn.fetchval(
                "SELECT p.actor_id FROM proj_pcs p "
                "JOIN campaigns c ON c.campaign_id = p.campaign_id AND c.branch_id = p.branch_id "
                "WHERE p.campaign_id = $1 AND p.participant_id = $2 AND p.active "
                "ORDER BY p.actor_id LIMIT 1",
                campaign_id,
                participant_id,
            )
        return str(actor_id) if actor_id is not None else None

    async def campaign_pcs(self, campaign_id: str) -> list[str]:
        """All active PC actor ids bound to a campaign, on its own branch (OQ-7). The engine uses
        the COUNT to decide an UNBOUND participant's fallback: 0 → a no-PC (Phase-1) campaign, act
        with no PC; 1 → safe solo fallback; ≥2 → a PARTY, where an unbound participant is refused
        rather than silently driving another player's PC (cross-phase review P7-P2/P3)."""
        async with self.pool.acquire() as conn:
            rows = await conn.fetch(
                "SELECT DISTINCT p.actor_id FROM proj_pcs p "
                "JOIN campaigns c ON c.campaign_id = p.campaign_id AND c.branch_id = p.branch_id "
                "WHERE p.campaign_id = $1 AND p.active ORDER BY p.actor_id",
                campaign_id,
            )
        return [str(r["actor_id"]) for r in rows]

    async def has_seat(self, campaign_id: str, participant_id: str) -> bool:
        async with self.pool.acquire() as conn:
            if await conn.fetchval(
                "SELECT EXISTS (SELECT 1 FROM proj_pcs p JOIN campaigns c "
                "ON c.campaign_id = p.campaign_id AND c.branch_id = p.branch_id "
                "WHERE p.campaign_id = $1 AND p.participant_id = $2)",
                campaign_id,
                participant_id,
            ):
                return True
            # A released character someone else took up is bound to them now, and the projection
            # keeps one participant a character: the log still says who played it before.
            return bool(
                await conn.fetchval(
                    """
                    WITH RECURSIVE chain AS (
                        SELECT c.commit_id, c.parent_id
                        FROM campaigns k JOIN branches b ON b.branch_id = k.branch_id
                        JOIN commits c ON c.commit_id = b.head_commit
                        WHERE k.campaign_id = $1
                        UNION ALL
                        SELECT c.commit_id, c.parent_id
                        FROM chain JOIN LATERAL (
                            SELECT * FROM commits WHERE commit_id = chain.parent_id OFFSET 0
                        ) c ON true
                    )
                    SELECT EXISTS (
                        SELECT 1 FROM chain JOIN events e ON e.commit_id = chain.commit_id
                        WHERE e.event_type = 'PCBound'
                          AND e.payload->>'campaign_id' = $1
                          AND e.payload->>'participant_id' = $2
                    )
                    """,
                    campaign_id,
                    participant_id,
                )
            )

    async def pc_seats(self, campaign_id: str) -> list[str]:
        """Participant ids seated as active PCs, in DURABLE BIND ORDER (docs/18 B10, D-39) — the
        arbiter ring order, recovered from the PCBound/PCReleased log so it is stable across
        reconnect/restart (unlike live WS-connect race order) WITHOUT event-sourcing any turn
        state (D-31 kept). Why the log and not `campaign_pcs`: that (and `active_pcs`) uses
        `ORDER BY actor_id`, which mis-sorts ADOPTED PCs (an adopted actor's ULID reflects its
        original creation, not its binding), and snapshots serialize proj_pcs by all columns —
        both destroy insertion order. So we walk the events on the campaign's own branch ancestry
        (branch-scoped like `pc_for_participant`), ordered by (depth, seq): first-ever PCBound per
        participant fixes the seat; PCReleased drops them; a re-bind returns them to that seat."""
        async with self.pool.acquire() as conn:
            camp = await conn.fetchrow(
                "SELECT branch_id FROM campaigns WHERE campaign_id = $1", campaign_id
            )
            if camp is None:
                return []
            rows = await conn.fetch(
                """
                WITH RECURSIVE chain AS (
                    SELECT c.commit_id, c.parent_id, c.depth
                    FROM branches b JOIN commits c ON c.commit_id = b.head_commit
                    WHERE b.branch_id = $1
                    UNION ALL
                    SELECT c.commit_id, c.parent_id, c.depth
                    FROM chain JOIN LATERAL (
                        SELECT * FROM commits WHERE commit_id = chain.parent_id OFFSET 0
                    ) c ON true
                )
                SELECT e.event_type, e.payload->>'participant_id' AS participant_id
                FROM chain JOIN events e ON e.commit_id = chain.commit_id
                WHERE e.event_type IN ('PCBound', 'PCReleased')
                  AND e.payload->>'campaign_id' = $2
                ORDER BY chain.depth ASC, e.seq ASC
                """,
                camp["branch_id"],
                campaign_id,
            )
        order: list[str] = []  # first-ever PCBound order (the seat, never forgotten)
        active: set[str] = set()  # currently bound (a released participant leaves this set)
        for r in rows:
            pid = r["participant_id"]
            if pid is None:
                continue
            if r["event_type"] == "PCBound":
                if pid not in order:
                    order.append(pid)
                active.add(pid)
            else:  # PCReleased
                active.discard(pid)
        return [p for p in order if p in active]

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
        """Seat an ADDITIONAL participant's PC on a LIVE campaign (docs/08, OQ-7) — the party-join
        path `start_campaign` only did for the first participant. Adopt an existing branch actor or
        create a fresh PC; emits (ActorCreated if fresh) + PCBound (+ SheetUpdated + starting items)
        in one commit. Idempotent: returns the existing PC if the participant is already bound.
        Returns the bound PC actor_id."""
        existing = await self.pc_for_participant(campaign_id, participant_id)
        if existing is not None:
            return existing  # already seated — a re-join is a no-op
        if (adopt_actor_id is None) == (new_pc_name is None):
            raise ValueError("bind_pc needs exactly one of adopt_actor_id / new_pc_name")
        campaign = await self.get_campaign(campaign_id)
        if campaign is None:
            raise KeyError(f"unknown campaign {campaign_id!r}")
        branch_id = campaign.branch_id
        events: list[DomainEvent] = []
        if adopt_actor_id is not None:
            pc_actor_id = adopt_actor_id
        else:
            pc_actor_id = new_pc_id or new_id()
            events.append(
                actor_created(actor_id=pc_actor_id, name=new_pc_name or "", tier=2, role="pc")
            )
        events.append(
            pc_bound(actor_id=pc_actor_id, participant_id=participant_id, campaign_id=campaign_id)
        )
        if pc_sheet is not None:
            events.append(
                sheet_updated(
                    actor_id=pc_actor_id,
                    sheet=pc_sheet,
                    ruleset_id=ruleset_id or campaign.ruleset_id,
                )
            )
        for entry in starting_items or []:
            name, data, kind = gear_item(entry)
            events.append(
                item_created(
                    item_id=f"i:{new_id()}", name=name, owner_ref=pc_actor_id, data=data, kind=kind
                )
            )
        async with self.pool.acquire() as conn, conn.transaction():
            await _lock_branch(conn, branch_id)  # before the checks, or two joins could both pass
            seated = await conn.fetchval(
                "SELECT actor_id FROM proj_pcs WHERE branch_id = $1 AND campaign_id = $2 "
                "AND participant_id = $3 AND active",
                branch_id,
                campaign_id,
                participant_id,
            )
            if seated is not None:  # the same participant joined twice at once
                return str(seated)
            if adopt_actor_id is not None:
                known = await conn.fetchval(
                    "SELECT 1 FROM proj_actors WHERE branch_id = $1 AND actor_id = $2",
                    branch_id,
                    adopt_actor_id,
                )
                if known is None:
                    raise ValueError(f"cannot adopt unknown actor {adopt_actor_id!r} on branch")
                # Do not let a second participant adopt an actor already an ACTIVE PC: the
                # projector's actor-keyed PCBound upsert would silently reassign it, clobbering
                # the first participant's binding (P7-P2 review). Two players can't share a PC.
                taken = await conn.fetchval(
                    "SELECT 1 FROM proj_pcs WHERE branch_id = $1 AND actor_id = $2 AND active",
                    branch_id,
                    adopt_actor_id,
                )
                if taken is not None:
                    raise ValueError(
                        f"actor {adopt_actor_id!r} is already an active PC — pick another to adopt"
                    )
            await self._append(conn, branch_id, events)
        return pc_actor_id

    async def current_world_time(self, branch_id: str) -> int:
        """The branch's latest in-fiction day (max over its ancestry; 0 if unset)."""
        async with self.pool.acquire() as conn:
            return await self._current_day(conn, branch_id)

    async def current_world_time_batch(self, branch_ids: list[str]) -> dict[str, int]:
        """The in-fiction day for many branches at once (docs/18 B5 - a cross-branch read).
        One recursive walk seeded from every requested head, carrying its origin branch, so a
        branch tree costs one round-trip instead of one per branch. Branches with no world_time
        events are absent from the result; callers default them to 0. Empty input -> empty dict."""
        if not branch_ids:
            return {}
        async with self.pool.acquire() as conn:
            rows = await conn.fetch(
                """
                WITH RECURSIVE chain AS (
                    SELECT b.branch_id AS origin, c.commit_id, c.parent_id
                    FROM branches b JOIN commits c ON c.commit_id = b.head_commit
                    WHERE b.branch_id = ANY($1::text[])
                    UNION ALL
                    SELECT chain.origin, c.commit_id, c.parent_id
                    FROM chain JOIN LATERAL (
                        SELECT * FROM commits WHERE commit_id = chain.parent_id OFFSET 0
                    ) c ON true
                )
                SELECT origin, max((e.world_time->>'day')::int) AS day
                FROM chain JOIN events e ON e.commit_id = chain.commit_id
                GROUP BY origin
                """,
                branch_ids,
            )
        return {r["origin"]: int(r["day"]) for r in rows if r["day"] is not None}

    @staticmethod
    async def _current_day(conn: asyncpg.Connection, branch_id: str) -> int:
        day = await conn.fetchval(
            """
            WITH RECURSIVE chain AS (
                SELECT c.commit_id, c.parent_id
                FROM branches b JOIN commits c ON c.commit_id = b.head_commit
                WHERE b.branch_id = $1
                UNION ALL
                SELECT c.commit_id, c.parent_id
                FROM chain JOIN LATERAL (
                    SELECT * FROM commits WHERE commit_id = chain.parent_id OFFSET 0
                ) c ON true
            )
            SELECT max((e.world_time->>'day')::int)
            FROM chain JOIN events e ON e.commit_id = chain.commit_id
            """,
            branch_id,
        )
        return int(day) if day is not None else 0

    # --- the timeline ---

    async def append_beat(
        self,
        branch_id: str,
        events: list[DomainEvent],
        *,
        expected_head: str | None = None,
        sheets_read: dict[str, dict[str, Any] | None] | None = None,
    ) -> Commit:
        async with self.pool.acquire() as conn, conn.transaction():
            if expected_head is not None or sheets_read:
                head = await _lock_branch(conn, branch_id)
                if expected_head is not None and head != expected_head:
                    raise StaleStateError("the story moved on meanwhile; read it again")
                for actor_id, seen in (sheets_read or {}).items():
                    now = await conn.fetchval(
                        "SELECT sheet FROM proj_sheets WHERE branch_id = $1 AND actor_id = $2",
                        branch_id,
                        actor_id,
                    )
                    if now != seen:
                        raise StaleStateError("the character changed meanwhile; read it again")
            return await self._append(conn, branch_id, events)

    async def _append(
        self, conn: asyncpg.Connection, branch_id: str, events: list[DomainEvent]
    ) -> Commit:
        """The commit core, on a caller-provided connection/transaction — so a campaign
        start or a time-skip can commit its events atomically alongside its own writes."""
        check_provenance(events)  # a closed-tier cause its producer can't make (D-89)
        branch = await conn.fetchrow(
            "SELECT world_id, head_commit FROM branches WHERE branch_id = $1 FOR UPDATE",
            branch_id,
        )
        if branch is None:
            raise KeyError(f"unknown branch {branch_id!r}")
        parent_id = branch["head_commit"]
        parent_hash = None
        parent_depth = -1  # so genesis's child (parent_depth 0) lands at depth 1
        if parent_id is not None:
            parent = await conn.fetchrow(
                "SELECT commit_hash, depth FROM commits WHERE commit_id = $1", parent_id
            )
            parent_hash, parent_depth = parent["commit_hash"], parent["depth"]
        commit_id = new_id()
        commit_hash = compute_commit_hash(parent_hash, events)
        depth = parent_depth + 1
        await conn.execute(
            _INSERT_COMMIT,
            commit_id,
            branch["world_id"],
            parent_id,
            commit_hash,
            HASH_VERSION,
            depth,
        )
        await self._insert_events(conn, commit_id, events)
        # Project in the SAME transaction — projections never drift from the log.
        for event in events:
            await apply_event(conn, branch_id, event)
        await conn.execute(
            "UPDATE branches SET head_commit = $1 WHERE branch_id = $2",
            commit_id,
            branch_id,
        )
        # D-57: the outbox row joins THIS transaction — published iff the commit exists.
        await _outbox_row(conn, branch["world_id"], branch_id, commit_id)
        # Periodic snapshot: the branch's proj_* rows now equal state at this new
        # head, and state-at-a-commit is branch-independent — capture it verbatim.
        if depth > 0 and depth % self._snapshot_every == 0:
            await self._write_snapshot(conn, commit_id, branch_id)
        return Commit(
            commit_id=commit_id,
            world_id=branch["world_id"],
            parent_id=parent_id,
            commit_hash=commit_hash,
            depth=depth,
        )

    async def days_since_last_beat(self, branch_id: str) -> int:
        async with self.pool.acquire() as conn:
            days = await conn.fetchval(
                """
                WITH RECURSIVE chain AS (
                    SELECT c.commit_id, c.parent_id, c.depth
                    FROM branches b JOIN commits c ON c.commit_id = b.head_commit
                    WHERE b.branch_id = $1
                    UNION ALL
                    SELECT c.commit_id, c.parent_id, c.depth
                    FROM chain JOIN LATERAL (
                        SELECT * FROM commits WHERE commit_id = chain.parent_id OFFSET 0
                    ) c ON true
                ),
                last_beat AS (
                    SELECT max(chain.depth) AS depth FROM chain
                    JOIN events e ON e.commit_id = chain.commit_id
                    WHERE e.event_type = 'BeatResolved'
                )
                SELECT coalesce(sum(
                    (e.payload->>'to_day')::int - (e.payload->>'from_day')::int
                ), 0)
                FROM chain JOIN events e ON e.commit_id = chain.commit_id, last_beat
                WHERE e.event_type = 'TimeAdvanced' AND chain.depth > last_beat.depth
                  AND NOT (e.caused_by->>'kind' = 'player_action'
                           AND e.payload->>'reason' = 'play')
                """,
                branch_id,
            )
        return int(days or 0)  # no beat: last_beat.depth is NULL, so nothing is counted

    async def recent_beats(self, branch_id: str, limit: int) -> list[BeatResolvedPayload]:
        async with self.pool.acquire() as conn:
            rows = await conn.fetch(
                """
                WITH RECURSIVE chain AS (
                    SELECT c.commit_id, c.parent_id, 0 AS depth
                    FROM branches b JOIN commits c ON c.commit_id = b.head_commit
                    WHERE b.branch_id = $1
                    UNION ALL
                    SELECT c.commit_id, c.parent_id, chain.depth + 1
                    FROM chain JOIN LATERAL (
                        SELECT * FROM commits WHERE commit_id = chain.parent_id OFFSET 0
                    ) c ON true
                )
                SELECT e.payload
                FROM chain
                JOIN events e ON e.commit_id = chain.commit_id
                WHERE e.event_type = 'BeatResolved'
                ORDER BY chain.depth ASC, e.seq DESC
                LIMIT $2
                """,
                branch_id,
                limit,
            )
        # rows are newest-first; present oldest-first for chat reconstruction.
        return [BeatResolvedPayload(**r["payload"]) for r in reversed(rows)]

    async def synopses(
        self, branch_id: str, *, skip: int, first: int, last: int
    ) -> list[BeatResolvedPayload]:
        async with self.pool.acquire() as conn:
            rows = await conn.fetch(
                """
                WITH RECURSIVE chain AS (
                    SELECT c.commit_id, c.parent_id, c.depth
                    FROM branches b JOIN commits c ON c.commit_id = b.head_commit
                    WHERE b.branch_id = $1
                    UNION ALL
                    SELECT c.commit_id, c.parent_id, c.depth
                    FROM chain JOIN LATERAL (
                        SELECT * FROM commits WHERE commit_id = chain.parent_id OFFSET 0
                    ) c ON true
                ),
                told AS (
                    SELECT e.payload - 'narration' AS payload,
                           row_number() OVER (ORDER BY chain.depth DESC, e.seq DESC) AS back
                    FROM chain JOIN events e ON e.commit_id = chain.commit_id
                    WHERE e.event_type = 'BeatResolved'
                ),
                kept AS (
                    SELECT payload, back,
                           row_number() OVER (ORDER BY back) AS newest,
                           row_number() OVER (ORDER BY back DESC) AS oldest
                    FROM told WHERE back > $2 AND payload->>'synopsis' <> ''
                )
                SELECT payload FROM kept WHERE newest <= $4 OR oldest <= $3 ORDER BY back DESC
                """,
                branch_id,
                skip,
                first,
                last,
            )
        return [BeatResolvedPayload(**{**r["payload"], "narration": ""}) for r in rows]

    async def beat_records(self, branch_id: str, limit: int) -> list[BeatRecord]:
        """The last `limit` beats on the branch, oldest first, each with what its commit said
        (D-115): its checks, mode, what it created and the plots that moved until the next beat.
        Read from the branch's lineage, so a fork tells its story's past the same way."""
        async with self.pool.acquire() as conn:
            rows = await conn.fetch(
                """
                WITH RECURSIVE chain AS (
                    SELECT c.commit_id, c.parent_id, 0 AS depth
                    FROM branches b JOIN commits c ON c.commit_id = b.head_commit
                    WHERE b.branch_id = $1
                    UNION ALL
                    SELECT c.commit_id, c.parent_id, chain.depth + 1
                    FROM chain JOIN LATERAL (
                        SELECT * FROM commits WHERE commit_id = chain.parent_id OFFSET 0
                    ) c ON true
                ),
                beats AS (
                    SELECT chain.depth
                    FROM chain JOIN events e ON e.commit_id = chain.commit_id
                    WHERE e.event_type = 'BeatResolved'
                    ORDER BY chain.depth ASC, e.seq DESC
                    LIMIT $2
                )
                SELECT chain.commit_id, e.event_type,
                       -- a fight's events only mark the beat as a fight's: their payloads
                       -- (whole sheets, every trace) stay in the database. A player's own
                       -- turn keeps what a client shows of it (D-118): the action, its result
                       -- and the roll the ruleset lets that player see.
                       CASE WHEN e.event_type = 'EncounterTurnTaken'
                            THEN jsonb_build_object(
                                'actor_id', e.payload->'actor_id',
                                'action', e.payload->'action',
                                'result', e.payload->'result',
                                'chosen', CASE WHEN e.payload->'chosen' IS NULL
                                                 OR e.payload->'chosen' = 'null'::jsonb
                                               THEN 'null'::jsonb ELSE '{}'::jsonb END,
                                'player_view', e.payload->'player_view',
                                'views', COALESCE(e.payload->'views', '{}'::jsonb))
                            WHEN e.event_type LIKE 'Encounter%' THEN '{}'::jsonb
                            ELSE e.payload END AS payload
                FROM chain JOIN events e ON e.commit_id = chain.commit_id
                WHERE chain.depth <= (SELECT max(depth) FROM beats)
                  AND e.event_type = ANY($3::text[])
                ORDER BY chain.depth DESC, e.seq ASC
                """,
                branch_id,
                limit,
                list(BEAT_RECORD_EVENTS),
            )
            stakes = await conn.fetch(
                "SELECT thread_id, stakes FROM proj_threads WHERE branch_id = $1", branch_id
            )
        return beat_records(
            [(r["commit_id"], r["event_type"], r["payload"]) for r in rows],
            {r["thread_id"]: r["stakes"] for r in stakes},
        )

    # --- branching: markers, snapshots, fork, materialization (docs/03, 07) ---

    async def get_world(self, world_id: str) -> World | None:
        async with self.pool.acquire() as conn:
            row = await conn.fetchrow(
                _WORLD_SELECT + "WHERE w.world_id = $1",
                world_id,
            )
        return _world(dict(row), row["genesis"]) if row else None

    async def list_worlds(self) -> list[World]:
        """All worlds (docs/18 B3 — a consumer's lobby needs discovery). Ordered by id."""
        async with self.pool.acquire() as conn:
            rows = await conn.fetch(_WORLD_SELECT + "ORDER BY w.world_id")
        return [_world(dict(r), r["genesis"]) for r in rows]

    async def world_manifest(self, world_id: str) -> dict[str, Any]:
        """The manifest a world was made from, kept on its WorldGenesis (D-104); {} for a world
        made without a pack, or before worlds kept it."""
        async with self.pool.acquire() as conn:
            row = await conn.fetchrow(_WORLD_SELECT + "WHERE w.world_id = $1", world_id)
        if row is None or row["genesis"] is None:
            return {}
        return dict(row["genesis"].get("manifest") or {})

    async def list_campaigns(self, world_id: str | None = None) -> list[Campaign]:
        """All campaigns, optionally scoped to a world (docs/18 B3). Ordered by id."""
        async with self.pool.acquire() as conn:
            base = (
                "SELECT campaign_id, world_id, branch_id, ruleset_id, ruleset_version, seed, "
                "ruleset_config, encounters "
                "FROM campaigns"
            )
            if world_id is None:
                rows = await conn.fetch(base + " ORDER BY campaign_id")
            else:
                rows = await conn.fetch(
                    base + " WHERE world_id = $1 ORDER BY campaign_id", world_id
                )
        return [Campaign(**dict(r)) for r in rows]

    async def get_branch(self, branch_id: str) -> BranchInfo | None:
        async with self.pool.acquire() as conn:
            row = await conn.fetchrow(_BRANCH_SELECT + "WHERE b.branch_id = $1", branch_id)
        return BranchInfo(**dict(row)) if row else None

    async def get_branch_by_name(self, world_id: str, name: str) -> BranchInfo | None:
        async with self.pool.acquire() as conn:
            row = await conn.fetchrow(
                _BRANCH_SELECT + "WHERE b.world_id = $1 AND b.name = $2 ORDER BY head_depth DESC",
                world_id,
                name,
            )
        return BranchInfo(**dict(row)) if row else None

    async def list_branches(self, world_id: str) -> list[BranchInfo]:
        async with self.pool.acquire() as conn:
            rows = await conn.fetch(
                _BRANCH_SELECT + "WHERE b.world_id = $1 ORDER BY head_depth ASC, b.name ASC",
                world_id,
            )
        return [BranchInfo(**dict(r)) for r in rows]

    async def create_marker(self, world_id: str, name: str, branch_id: str) -> Marker:
        """Mark a branch's current head with a name (docs/03). Also snapshots that
        commit — markers are the guaranteed snapshot points a fork can root from."""
        async with self.pool.acquire() as conn, conn.transaction():
            # FOR UPDATE serializes against concurrent append_beat on this branch (which
            # also locks the row) — otherwise, under READ COMMITTED, an append could advance
            # the head between this read and snapshot_state below, storing state-at-Y under X.
            head = await conn.fetchval(
                "SELECT head_commit FROM branches WHERE branch_id = $1 AND world_id = $2 "
                "FOR UPDATE",
                branch_id,
                world_id,
            )
            if head is None:
                raise KeyError(f"unknown branch {branch_id!r} in world {world_id!r}")
            marker_id = new_id()
            try:
                await conn.execute(
                    "INSERT INTO markers (marker_id, world_id, name, commit_id) "
                    "VALUES ($1, $2, $3, $4)",
                    marker_id,
                    world_id,
                    name,
                    head,
                )
            except asyncpg.UniqueViolationError as exc:
                raise ValueError(f"marker {name!r} already exists in this world") from exc
            await self._write_snapshot(conn, head, branch_id)
            return Marker(marker_id=marker_id, world_id=world_id, name=name, commit_id=head)

    async def list_markers(self, world_id: str) -> list[Marker]:
        async with self.pool.acquire() as conn:
            rows = await conn.fetch(
                "SELECT marker_id, world_id, name, commit_id FROM markers "
                "WHERE world_id = $1 ORDER BY created_at ASC, name ASC",
                world_id,
            )
        return [Marker(**dict(r)) for r in rows]

    async def resolve_ref(self, world_id: str, ref: str) -> str:
        """A marker name or a raw commit_id → a commit_id. Markers win on collision."""
        async with self.pool.acquire() as conn:
            return await self._resolve_ref(conn, world_id, ref)

    # --- privacy wipe (D-99): removal of a world or a branch, not a change inside one ---

    async def delete_world(self, world_id: str) -> dict[str, int]:
        async with self.pool.acquire() as conn, conn.transaction():
            # Lock before reading anything (review), in the order a beat takes them — its branch
            # row, then the world row through the commit's key — so the two can't deadlock: the
            # branches first (a beat in flight finishes), then the world (a fork or a new campaign
            # in flight finishes; later ones find the world gone), then the branches again, which
            # now include a fork that committed while we waited.
            await conn.fetch("SELECT 1 FROM branches WHERE world_id = $1 FOR UPDATE", world_id)
            if (
                await conn.fetchval("SELECT 1 FROM worlds WHERE world_id = $1 FOR UPDATE", world_id)
                is None
            ):
                raise KeyError(world_id)
            branches = [
                r["branch_id"]
                for r in await conn.fetch(
                    "SELECT branch_id FROM branches WHERE world_id = $1 FOR UPDATE", world_id
                )
            ]
            commits = "SELECT commit_id FROM commits WHERE world_id = $1"
            gone: dict[str, int] = {}

            async def wipe(kind: str, sql: str, *args: Any) -> None:
                gone[kind] = gone.get(kind, 0) + int((await conn.execute(sql, *args)).split()[-1])

            await wipe(
                "session_tokens",
                "DELETE FROM session_tokens WHERE campaign_id IN "
                "(SELECT campaign_id FROM campaigns WHERE world_id = $1)",
                world_id,
            )
            await wipe(
                "participant_notes", "DELETE FROM participant_notes WHERE world_ref = $1", world_id
            )
            for section in _SNAPSHOT_TABLES:
                await wipe(
                    "projection_rows",
                    f"DELETE FROM proj_{section} WHERE branch_id = ANY($1::text[])",
                    branches,
                )
            hashes = [
                r["content_hash"]
                for r in await conn.fetch(
                    "DELETE FROM memory_index WHERE branch_id = ANY($1::text[]) "
                    "RETURNING content_hash",
                    branches,
                )
            ]
            gone["memories"] = len(hashes)
            await wipe("outbox", "DELETE FROM outbox WHERE world_id = $1", world_id)
            await wipe("markers", "DELETE FROM markers WHERE world_id = $1", world_id)
            await wipe(
                "snapshots", f"DELETE FROM snapshots WHERE commit_id IN ({commits})", world_id
            )
            await wipe("events", f"DELETE FROM events WHERE commit_id IN ({commits})", world_id)
            await wipe("campaigns", "DELETE FROM campaigns WHERE world_id = $1", world_id)
            await wipe("branches", "DELETE FROM branches WHERE world_id = $1", world_id)
            await wipe("commits", "DELETE FROM commits WHERE world_id = $1", world_id)
            await wipe(
                "llm_calls",
                "DELETE FROM llm_calls WHERE world_id = $1 OR branch_id = ANY($2::text[])",
                world_id,
                branches,
            )
            await wipe("worlds", "DELETE FROM worlds WHERE world_id = $1", world_id)
            await wipe("embeddings", _ORPHAN_EMBEDDINGS, list(set(hashes)))
        return gone

    async def delete_branch(
        self, branch_id: str, *, only_campaign: str | None = None
    ) -> dict[str, int]:
        async with self.pool.acquire() as conn, conn.transaction():
            world_id = await conn.fetchval(
                "SELECT world_id FROM branches WHERE branch_id = $1", branch_id
            )
            if world_id is None:
                raise KeyError(branch_id)
            # The branch row, then the world row — a beat's own order, so no deadlock (review): a
            # beat in flight on it finishes first, and a fork from one of its commits or a new
            # campaign on it waits until the removal is done instead of racing it.
            row = await conn.fetchrow(
                "SELECT world_id, name FROM branches WHERE branch_id = $1 FOR UPDATE", branch_id
            )
            if row is None:
                raise KeyError(branch_id)
            await conn.execute("SELECT 1 FROM worlds WHERE world_id = $1 FOR UPDATE", world_id)
            if row["name"] == "main":
                raise ValueError("a world's main branch can't be deleted: delete the world")
            if only_campaign is not None:  # a campaign removal: it must be the branch's only one
                others = [
                    r["campaign_id"]
                    for r in await conn.fetch(
                        "SELECT campaign_id FROM campaigns WHERE branch_id = $1 "
                        "AND campaign_id <> $2",
                        branch_id,
                        only_campaign,
                    )
                ]
                if others:
                    raise ValueError(
                        f"its branch {row['name']!r} is shared with campaign(s) "
                        f"{', '.join(others)}: delete the branch to remove them all"
                    )
            # The commits only this branch reaches: its ancestry minus every other branch's.
            owned = [
                r["commit_id"]
                for r in await conn.fetch(
                    _ANCESTRY.format(heads="SELECT head_commit FROM branches WHERE branch_id = $1")
                    + " EXCEPT "
                    + _ANCESTRY.format(
                        heads="SELECT head_commit FROM branches "
                        "WHERE world_id = $2 AND branch_id <> $1"
                    ),
                    branch_id,
                    row["world_id"],
                )
            ]
            gone: dict[str, int] = {}

            async def wipe(kind: str, sql: str, *args: Any) -> None:
                gone[kind] = gone.get(kind, 0) + int((await conn.execute(sql, *args)).split()[-1])

            await wipe(
                "session_tokens",
                "DELETE FROM session_tokens WHERE campaign_id IN "
                "(SELECT campaign_id FROM campaigns WHERE branch_id = $1)",
                branch_id,
            )
            for section in _SNAPSHOT_TABLES:
                await wipe(
                    "projection_rows", f"DELETE FROM proj_{section} WHERE branch_id = $1", branch_id
                )
            hashes = [
                r["content_hash"]
                for r in await conn.fetch(
                    "DELETE FROM memory_index WHERE branch_id = $1 RETURNING content_hash",
                    branch_id,
                )
            ]
            gone["memories"] = len(hashes)
            await wipe(  # only its own commits' rows: a shared commit's stays (a fork reaches it)
                "outbox", "DELETE FROM outbox WHERE commit_id = ANY($1::text[])", owned
            )
            await wipe("markers", "DELETE FROM markers WHERE commit_id = ANY($1::text[])", owned)
            await wipe(
                "snapshots", "DELETE FROM snapshots WHERE commit_id = ANY($1::text[])", owned
            )
            await wipe("events", "DELETE FROM events WHERE commit_id = ANY($1::text[])", owned)
            await wipe("campaigns", "DELETE FROM campaigns WHERE branch_id = $1", branch_id)
            await wipe("branches", "DELETE FROM branches WHERE branch_id = $1", branch_id)
            await wipe("commits", "DELETE FROM commits WHERE commit_id = ANY($1::text[])", owned)
            await wipe("llm_calls", "DELETE FROM llm_calls WHERE branch_id = $1", branch_id)
            await wipe("embeddings", _ORPHAN_EMBEDDINGS, list(set(hashes)))
        return gone

    async def fork_branch(self, world_id: str, from_ref: str, name: str) -> Branch:
        """Branch from any commit (docs/03). The new ref shares history up to `from_ref`;
        its projections are materialized there (copy-on-fork), and memory-index rows in
        that ancestry are copied to point at the shared embeddings. New commits chain off
        `from_ref`, so sibling branches never see each other's post-fork events."""
        async with self.pool.acquire() as conn, conn.transaction():
            from_commit = await self._resolve_ref(conn, world_id, from_ref)
            new_branch_id = new_id()
            try:
                await conn.execute(
                    "INSERT INTO branches (branch_id, world_id, name, head_commit, forked_from) "
                    "VALUES ($1, $2, $3, $4, $4)",
                    new_branch_id,
                    world_id,
                    name,
                    from_commit,
                )
            except asyncpg.UniqueViolationError as exc:
                # Branch names are unique per world (git-like); 'main' is always taken.
                raise ValueError(f"branch {name!r} already exists in this world") from exc
            ancestry = await self._ancestry(conn, from_commit)
            await self._materialize_into(conn, new_branch_id, ancestry)
            await self._copy_memory(conn, new_branch_id, [c["commit_id"] for c in ancestry])
            return Branch(
                branch_id=new_branch_id,
                world_id=world_id,
                name=name,
                head_commit=from_commit,
                forked_from=from_commit,
            )

    async def lineage(self, branch_id: str, limit: int = 50) -> list[LineageEntry]:
        """A branch's commit lineage, head→genesis — the `uro log` view. Per-branch
        lineage only; branches don't merge, so this never crosses into a sibling (docs/02)."""
        async with self.pool.acquire() as conn:
            commits = await conn.fetch(
                """
                WITH RECURSIVE chain AS (
                    SELECT c.commit_id, c.parent_id, c.depth
                    FROM branches b JOIN commits c ON c.commit_id = b.head_commit
                    WHERE b.branch_id = $1
                    UNION ALL
                    SELECT c.commit_id, c.parent_id, c.depth
                    FROM chain JOIN LATERAL (
                        SELECT * FROM commits WHERE commit_id = chain.parent_id OFFSET 0
                    ) c ON true
                )
                SELECT commit_id, depth FROM chain ORDER BY depth DESC LIMIT $2
                """,
                branch_id,
                limit,
            )
            ids = [r["commit_id"] for r in commits]
            if not ids:
                return []
            events = await conn.fetch(
                "SELECT commit_id, seq, event_type, payload FROM events "
                "WHERE commit_id = ANY($1::text[]) ORDER BY commit_id, seq",
                ids,
            )
            markers = await conn.fetch(
                "SELECT commit_id, name FROM markers WHERE commit_id = ANY($1::text[])",
                ids,
            )
        by_commit: dict[str, list[asyncpg.Record]] = {}
        for e in events:
            by_commit.setdefault(e["commit_id"], []).append(e)
        marks: dict[str, list[str]] = {}
        for m in markers:
            marks.setdefault(m["commit_id"], []).append(m["name"])
        return [
            _lineage_entry(
                c["commit_id"],
                c["depth"],
                by_commit.get(c["commit_id"], []),
                marks.get(c["commit_id"], []),
            )
            for c in commits
        ]

    async def commit_detail(self, world_id: str, commit_id: str) -> BundleCommit | None:
        """One commit's metadata + its ordered events, world-scoped (BE-4). None if the commit is
        not in this world. Reuses the export commit/event transport shapes."""
        async with self.pool.acquire() as conn:
            c = await conn.fetchrow(
                "SELECT commit_id, parent_id, depth, commit_hash FROM commits "
                "WHERE commit_id = $1 AND world_id = $2",
                commit_id,
                world_id,
            )
            if c is None:
                return None
            event_rows = await conn.fetch(
                "SELECT event_id, seq, event_type, entity_refs, world_time, caused_by, payload "
                "FROM events WHERE commit_id = $1 ORDER BY seq ASC",
                commit_id,
            )
        return BundleCommit(
            commit_id=c["commit_id"],
            parent_id=c["parent_id"],
            depth=c["depth"],
            commit_hash=c["commit_hash"],
            events=[_bundle_event(e) for e in event_rows],
        )

    async def branch_events(
        self,
        branch_id: str,
        *,
        event_type: str | None = None,
        entity_ref: str | None = None,
        caused_by: str | None = None,
        limit: int = 50,
    ) -> list[BundleEvent]:
        """Raw events along a branch's lineage (head→genesis), optionally filtered. Reuses the
        `lineage` recursive walk; a NULL filter arg is a no-op (SQL `$n IS NULL OR …`)."""
        async with self.pool.acquire() as conn:
            rows = await conn.fetch(
                """
                WITH RECURSIVE chain AS (
                    SELECT c.commit_id, c.parent_id, c.depth
                    FROM branches b JOIN commits c ON c.commit_id = b.head_commit
                    WHERE b.branch_id = $1
                    UNION ALL
                    SELECT c.commit_id, c.parent_id, c.depth
                    FROM chain JOIN LATERAL (
                        SELECT * FROM commits WHERE commit_id = chain.parent_id OFFSET 0
                    ) c ON true
                )
                SELECT e.event_id, e.seq, e.event_type, e.entity_refs, e.world_time,
                       e.caused_by, e.payload, ch.depth
                FROM events e JOIN chain ch ON e.commit_id = ch.commit_id
                WHERE ($2::text IS NULL OR e.event_type = $2)
                  AND ($3::text IS NULL OR $3 = ANY(e.entity_refs))
                  AND ($4::text IS NULL OR e.caused_by->>'kind' = $4)
                ORDER BY ch.depth DESC, e.seq DESC
                LIMIT $5
                """,
                branch_id,
                event_type,
                entity_ref,
                caused_by,
                limit,
            )
        return [_bundle_event(r) for r in rows]

    # --- places projection (docs/02); used by the meteor test and `uro log` ---

    async def get_place(self, branch_id: str, place_id: str) -> PlaceView | None:
        async with self.pool.acquire() as conn:
            row = await conn.fetchrow(
                "SELECT place_id, name, kind, status, description FROM proj_places "
                "WHERE branch_id = $1 AND place_id = $2",
                branch_id,
                place_id,
            )
        return PlaceView(**dict(row)) if row else None

    async def list_places(self, branch_id: str) -> list[PlaceView]:
        async with self.pool.acquire() as conn:
            rows = await conn.fetch(
                "SELECT place_id, name, kind, status, description FROM proj_places "
                "WHERE branch_id = $1 ORDER BY place_id",
                branch_id,
            )
        return [PlaceView(**dict(r)) for r in rows]

    async def list_factions(self, branch_id: str) -> list[FactionView]:
        async with self.pool.acquire() as conn:
            rows = await conn.fetch(
                "SELECT faction_id, name, kind, description FROM proj_factions "
                "WHERE branch_id = $1 ORDER BY faction_id",
                branch_id,
            )
        return [FactionView(**dict(r)) for r in rows]

    async def get_faction(self, branch_id: str, faction_id: str) -> FactionView | None:
        async with self.pool.acquire() as conn:
            row = await conn.fetchrow(
                "SELECT faction_id, name, kind, description FROM proj_factions "
                "WHERE branch_id = $1 AND faction_id = $2",
                branch_id,
                faction_id,
            )
        return FactionView(**dict(row)) if row else None

    async def list_edges(self, branch_id: str, rel_type: str | None = None) -> list[EdgeView]:
        """The graph's edges on a branch (docs/07), optionally filtered by relation type."""
        async with self.pool.acquire() as conn:
            if rel_type is None:
                rows = await conn.fetch(
                    "SELECT src, rel_type, dst, weight FROM proj_edges "
                    "WHERE branch_id = $1 ORDER BY src, rel_type, dst",
                    branch_id,
                )
            else:
                rows = await conn.fetch(
                    "SELECT src, rel_type, dst, weight FROM proj_edges "
                    "WHERE branch_id = $1 AND rel_type = $2 ORDER BY src, dst",
                    branch_id,
                    rel_type,
                )
        return [EdgeView(**dict(r)) for r in rows]

    async def list_threads(self, branch_id: str) -> list[ThreadView]:
        """A branch's conflict-seed threads (docs/09), authored + AI-backfilled (provenance)."""
        async with self.pool.acquire() as conn:
            rows = await conn.fetch(
                "SELECT thread_id, stakes, state, provenance, ends_in_play, developments, "
                "beats_live "
                "FROM proj_threads WHERE branch_id = $1 ORDER BY thread_id",
                branch_id,
            )
        return [ThreadView(**dict(r)) for r in rows]

    async def get_counter(self, branch_id: str, scope_ref: str, key: str) -> int:
        """A Computation-Layer integer counter (docs/19, D-34); 0 when absent."""
        async with self.pool.acquire() as conn:
            value = await conn.fetchval(
                "SELECT value FROM proj_counters "
                "WHERE branch_id = $1 AND scope_ref = $2 AND key = $3",
                branch_id,
                scope_ref,
                key,
            )
        return int(value) if value is not None else 0

    async def list_counters(self, branch_id: str, scope_ref: str) -> list[tuple[str, int]]:
        """All (key, value) counters on a scope entity, ordered by key."""
        async with self.pool.acquire() as conn:
            rows = await conn.fetch(
                "SELECT key, value FROM proj_counters WHERE branch_id = $1 AND scope_ref = $2 "
                "ORDER BY key",
                branch_id,
                scope_ref,
            )
        return [(r["key"], int(r["value"])) for r in rows]

    # --- participant memory (docs/18 B8): NOT branch-scoped, NOT a projection, NOT copied by a
    # fork — a player's out-of-world notes keyed on (participant_id, world_ref). ---

    async def participant_remember(
        self,
        participant_id: str,
        world_ref: str,
        text: str,
        *,
        key: str | None = None,
        pinned: bool = False,
        entity_refs: list[str] | None = None,
    ) -> str:
        note_key = key or hashlib.sha256(text.strip().encode()).hexdigest()[:16]
        async with self.pool.acquire() as conn:
            await conn.execute(
                "INSERT INTO participant_notes (participant_id, world_ref, key, text, pinned, "
                "entity_refs) VALUES ($1, $2, $3, $4, $5, $6) "
                "ON CONFLICT (participant_id, world_ref, key) DO UPDATE SET "
                "text = EXCLUDED.text, pinned = EXCLUDED.pinned, "
                "entity_refs = EXCLUDED.entity_refs",
                participant_id,
                world_ref,
                note_key,
                text,
                pinned,
                entity_refs or [],
            )
        return note_key

    async def participant_forget(self, participant_id: str, world_ref: str, key: str) -> bool:
        async with self.pool.acquire() as conn:
            gone = await conn.fetchval(
                "DELETE FROM participant_notes WHERE participant_id = $1 AND world_ref = $2 "
                "AND key = $3 RETURNING key",
                participant_id,
                world_ref,
                key,
            )
        return gone is not None

    async def participant_notes(self, participant_id: str, world_ref: str) -> list[ParticipantNote]:
        async with self.pool.acquire() as conn:
            rows = await conn.fetch(
                "SELECT key, text, pinned, entity_refs FROM participant_notes "
                "WHERE participant_id = $1 AND world_ref = $2 ORDER BY key",
                participant_id,
                world_ref,
            )
        return [
            ParticipantNote(
                key=r["key"], text=r["text"], pinned=r["pinned"], entity_refs=list(r["entity_refs"])
            )
            for r in rows
        ]

    # --- Session tokens (docs/18 B10, D-39): a durable, hashed, revocable registry, OFF the branch
    # axis (like participant_notes) — never a proj_*, never event-sourced, never forked. Only
    # sha256(token) reaches the store; the plaintext is minted server-side and never persisted. ---

    async def mint_token(self, token_hash: str, participant_id: str, campaign_id: str) -> None:
        async with self.pool.acquire() as conn:
            await conn.execute(
                "INSERT INTO session_tokens (token_hash, participant_id, campaign_id) "
                "VALUES ($1, $2, $3) ON CONFLICT (token_hash) DO UPDATE SET "
                "participant_id = EXCLUDED.participant_id, campaign_id = EXCLUDED.campaign_id, "
                "revoked = false",
                token_hash,
                participant_id,
                campaign_id,
            )

    async def revoke_token(self, token_hash: str) -> bool:
        async with self.pool.acquire() as conn:
            # Only report True when a LIVE token was actually revoked (not an unknown/already-
            # revoked hash) — the endpoint uses this to distinguish a real revoke from a no-op.
            row = await conn.fetchrow(
                "UPDATE session_tokens SET revoked = true "
                "WHERE token_hash = $1 AND revoked = false RETURNING token_hash",
                token_hash,
            )
        return row is not None

    async def list_session_tokens(self) -> list[tuple[str, str, str]]:
        async with self.pool.acquire() as conn:
            rows = await conn.fetch(
                "SELECT token_hash, participant_id, campaign_id "
                "FROM session_tokens WHERE NOT revoked"
            )
        return [(r["token_hash"], r["participant_id"], r["campaign_id"]) for r in rows]

    async def campaign_tokens(self, campaign_id: str) -> list[TokenInfo]:
        async with self.pool.acquire() as conn:
            rows = await conn.fetch(
                "SELECT token_hash, participant_id, created_at, revoked FROM session_tokens "
                "WHERE campaign_id = $1 ORDER BY created_at, token_hash",
                campaign_id,
            )
        return [
            TokenInfo(
                token_id=r["token_hash"][:12],
                participant_id=r["participant_id"],
                created_at=r["created_at"],
                revoked=r["revoked"],
            )
            for r in rows
        ]

    async def revoke_participant_tokens(self, campaign_id: str, participant_id: str) -> list[str]:
        async with self.pool.acquire() as conn:
            rows = await conn.fetch(
                "UPDATE session_tokens SET revoked = true "
                "WHERE campaign_id = $1 AND participant_id = $2 AND NOT revoked "
                "RETURNING token_hash",
                campaign_id,
                participant_id,
            )
        return [r["token_hash"] for r in rows]

    # --- Model-connection registry (D-47, docs/20) — instance-level, OFF THE BRANCH/EVENT AXIS ---

    async def add_credential(
        self,
        *,
        provider: str,
        access_token: str | None,
        refresh_token: str | None = None,
        auth_mode: str = "api_key",
    ) -> str:
        # Reject a control-char (CR/LF) in a secret: never valid in an HTTP header, and if stored it
        # makes httpx raise `Illegal header value b'Bearer sk-…'` at request-build — whose text
        # carries the PLAINTEXT KEY into the refresh/test error surfaces (review HIGH). Strip
        # surrounding whitespace (routine copy-paste) and refuse embedded CR/LF loudly at ingestion.
        access_token = clean_secret(access_token)
        refresh_token = clean_secret(refresh_token)
        # Encrypt BEFORE the DB ever sees it (app-level Fernet, env KEK) — no plaintext at rest.
        enc_access = encrypt_secret(access_token) if access_token is not None else None
        enc_refresh = encrypt_secret(refresh_token) if refresh_token is not None else None
        cid = new_id()
        async with self.pool.acquire() as conn:
            await conn.execute(
                "INSERT INTO provider_credentials (id, provider, access_token, refresh_token, "
                "auth_mode) VALUES ($1, $2, $3, $4, $5)",
                cid,
                provider,
                enc_access,
                enc_refresh,
                auth_mode,
            )
        return cid

    async def list_credentials(self) -> list[ProviderCredential]:
        async with self.pool.acquire() as conn:
            rows = await conn.fetch(
                "SELECT id, provider, auth_mode, last_refresh, "
                "access_token IS NOT NULL AS has_access, refresh_token IS NOT NULL AS has_refresh "
                "FROM provider_credentials ORDER BY created_at"
            )
        return [
            ProviderCredential(
                id=r["id"],
                provider=r["provider"],
                auth_mode=r["auth_mode"],
                has_access_token=r["has_access"],
                has_refresh_token=r["has_refresh"],
                last_refresh=r["last_refresh"],
            )
            for r in rows
        ]

    async def delete_credential(self, credential_id: str) -> bool:
        async with self.pool.acquire() as conn:
            row = await conn.fetchrow(
                "DELETE FROM provider_credentials WHERE id = $1 RETURNING id", credential_id
            )
        return row is not None

    async def get_secret(self, credential_id: str) -> tuple[str | None, str | None] | None:
        async with self.pool.acquire() as conn:
            row = await conn.fetchrow(
                "SELECT access_token, refresh_token FROM provider_credentials WHERE id = $1",
                credential_id,
            )
        if row is None:
            return None
        access = decrypt_secret(row["access_token"]) if row["access_token"] is not None else None
        refresh = decrypt_secret(row["refresh_token"]) if row["refresh_token"] is not None else None
        return access, refresh

    async def update_credential_tokens(
        self, credential_id: str, *, access_token: str, refresh_token: str | None = None
    ) -> bool:
        # Same ingestion hygiene as add_credential: refuse embedded CR/LF, strip surrounding
        # whitespace, then Fernet-encrypt before the DB sees the rotated tokens.
        access_token = clean_secret(access_token) or ""
        cleaned_refresh = clean_secret(refresh_token)
        enc_access = encrypt_secret(access_token)
        enc_refresh = encrypt_secret(cleaned_refresh) if cleaned_refresh is not None else None
        async with self.pool.acquire() as conn:
            row = await conn.fetchrow(
                "UPDATE provider_credentials SET access_token = $2, "
                "refresh_token = COALESCE($3, refresh_token), last_refresh = now(), "
                "updated_at = now() WHERE id = $1 RETURNING id",
                credential_id,
                enc_access,
                enc_refresh,
            )
        return row is not None

    # --- extraction policy (D-49): instance-level, off the event/branch axis ---
    async def get_extraction_policy(self) -> ExtractionPolicy:
        try:
            async with self.pool.acquire() as conn:
                row = await conn.fetchrow(
                    "SELECT extract_actors, extract_places, extract_factions, extract_threads, "
                    "extract_claims FROM extraction_policy WHERE id = 'singleton'"
                )
            if row is None:
                return ExtractionPolicy()
            return ExtractionPolicy(
                extract_actors=row["extract_actors"],
                extract_places=row["extract_places"],
                extract_factions=row["extract_factions"],
                extract_threads=row["extract_threads"],
                extract_claims=row["extract_claims"],
            )
        except asyncpg.UndefinedColumnError:
            # 022 not yet applied (D-50 code on a 021 DB): DON'T discard the operator's real 021
            # values — read the three columns that DO exist, default the two new ones ON (review).
            async with self.pool.acquire() as conn:
                row = await conn.fetchrow(
                    "SELECT extract_actors, extract_places, extract_claims "
                    "FROM extraction_policy WHERE id = 'singleton'"
                )
            if row is None:
                return ExtractionPolicy()
            return ExtractionPolicy(
                extract_actors=row["extract_actors"],
                extract_places=row["extract_places"],
                extract_claims=row["extract_claims"],
            )
        except asyncpg.UndefinedTableError:
            return ExtractionPolicy()  # pre-021 DB → nothing configured → all-on default

    async def set_extraction_policy(self, policy: ExtractionPolicy) -> None:
        async with self.pool.acquire() as conn:
            await conn.execute(
                "INSERT INTO extraction_policy (id, extract_actors, extract_places, "
                "extract_factions, extract_threads, extract_claims, updated_at) "
                "VALUES ('singleton', $1, $2, $3, $4, $5, now()) "
                "ON CONFLICT (id) DO UPDATE SET extract_actors = $1, extract_places = $2, "
                "extract_factions = $3, extract_threads = $4, extract_claims = $5, "
                "updated_at = now()",
                policy.extract_actors,
                policy.extract_places,
                policy.extract_factions,
                policy.extract_threads,
                policy.extract_claims,
            )

    @staticmethod
    def _connection_row(r: asyncpg.Record) -> ModelConnection:
        return ModelConnection(
            id=r["id"],
            name=r["name"],
            provider=r["provider"],
            base_url=r["base_url"],
            auth_id=r["auth_id"],
            is_enabled=r["is_enabled"],
            cached_models=r["cached_models"],  # jsonb codec → a list (or None)
        )

    async def add_connection(
        self,
        *,
        name: str,
        provider: str,
        base_url: str | None = None,
        auth_id: str | None = None,
    ) -> str:
        cid = new_id()
        async with self.pool.acquire() as conn:
            await conn.execute(
                "INSERT INTO model_connections (id, name, provider, base_url, auth_id) "
                "VALUES ($1, $2, $3, $4, $5)",
                cid,
                name,
                provider,
                base_url,
                auth_id,
            )
        return cid

    async def list_connections(self) -> list[ModelConnection]:
        async with self.pool.acquire() as conn:
            rows = await conn.fetch(
                "SELECT id, name, provider, base_url, auth_id, is_enabled, cached_models "
                "FROM model_connections ORDER BY created_at"
            )
        return [self._connection_row(r) for r in rows]

    async def get_connection(self, connection_id: str) -> ModelConnection | None:
        async with self.pool.acquire() as conn:
            row = await conn.fetchrow(
                "SELECT id, name, provider, base_url, auth_id, is_enabled, cached_models "
                "FROM model_connections WHERE id = $1",
                connection_id,
            )
        return self._connection_row(row) if row is not None else None

    async def set_connection_enabled(self, connection_id: str, enabled: bool) -> bool:
        async with self.pool.acquire() as conn:
            row = await conn.fetchrow(
                "UPDATE model_connections SET is_enabled = $2, updated_at = now() "
                "WHERE id = $1 RETURNING id",
                connection_id,
                enabled,
            )
        return row is not None

    async def set_connection_credential(self, connection_id: str, auth_id: str | None) -> bool:
        try:
            async with self.pool.acquire() as conn:
                row = await conn.fetchrow(
                    "UPDATE model_connections SET auth_id = $2, updated_at = now() "
                    "WHERE id = $1 RETURNING id",
                    connection_id,
                    auth_id,
                )
        except asyncpg.ForeignKeyViolationError as exc:  # the FK is the existence check
            raise ValueError(f"no such credential: {auth_id}") from exc
        return row is not None

    async def set_connection_models(self, connection_id: str, models: list[dict[str, str]]) -> bool:
        async with self.pool.acquire() as conn:
            row = await conn.fetchrow(
                "UPDATE model_connections SET cached_models = $2, updated_at = now() "
                "WHERE id = $1 RETURNING id",
                connection_id,
                models,  # jsonb codec encodes the list of {id, modality} dicts
            )
        return row is not None

    async def delete_connection(self, connection_id: str) -> bool:
        async with self.pool.acquire() as conn:
            row = await conn.fetchrow(
                "DELETE FROM model_connections WHERE id = $1 RETURNING id", connection_id
            )
        return row is not None

    async def set_role_binding(
        self, role: str, connection_id: str, model: str, *, reasoning_effort: str | None = None
    ) -> None:
        async with self.pool.acquire() as conn:
            await conn.execute(
                "INSERT INTO role_bindings (role, connection_id, model, reasoning_effort) "
                "VALUES ($1, $2, $3, $4) "
                "ON CONFLICT (role) DO UPDATE SET connection_id = EXCLUDED.connection_id, "
                "model = EXCLUDED.model, reasoning_effort = EXCLUDED.reasoning_effort, "
                "updated_at = now()",
                role,
                connection_id,
                model,
                reasoning_effort,
            )

    async def list_role_bindings(self) -> list[RoleBinding]:
        async with self.pool.acquire() as conn:
            rows = await conn.fetch(
                "SELECT role, connection_id, model, reasoning_effort FROM role_bindings "
                "ORDER BY role"
            )
        return [RoleBinding(**dict(r)) for r in rows]

    async def delete_role_binding(self, role: str) -> bool:
        async with self.pool.acquire() as conn:
            row = await conn.fetchrow(
                "DELETE FROM role_bindings WHERE role = $1 RETURNING role", role
            )
        return row is not None

    async def query_across(
        self, branch_ids: list[str], sections: list[str]
    ) -> dict[str, dict[str, list[dict[str, Any]]]]:
        """Read `sections` (proj_* projection names) across many branches at once (docs/18 B5): the
        core UI of a branching consumer (Hollowloop's loop tree) needed N-times-round-trips before;
        this is ONE query per section (`branch_id = ANY(...)`). Returns {branch_id: {section:
        [rows]}}, rows deterministically ordered. Unknown sections raise (typo-loud)."""
        _check_sections(sections)
        async with self.pool.acquire() as conn:
            return await self._query_sections(conn, branch_ids, sections)

    @staticmethod
    async def _query_sections(
        conn: asyncpg.Connection, branch_ids: list[str], sections: list[str]
    ) -> dict[str, dict[str, list[dict[str, Any]]]]:
        out: dict[str, dict[str, list[dict[str, Any]]]] = {
            b: {s: [] for s in sections} for b in branch_ids
        }
        for section in sections:
            cols = _SNAPSHOT_TABLES[section]
            rows = await conn.fetch(
                f"SELECT branch_id, {', '.join(cols)} FROM proj_{section} "
                f"WHERE branch_id = ANY($1::text[]) ORDER BY branch_id, {', '.join(cols)}",
                branch_ids,
            )
            for r in rows:
                d = dict(r)
                out[d.pop("branch_id")][section].append(d)
        return out

    async def state_at(
        self, world_id: str, ref: str, sections: list[str]
    ) -> tuple[str, dict[str, list[dict[str, Any]]]]:
        """The projections as they stood at ANY commit (a marker, an id, or a unique prefix) —
        `(commit_id, {section: rows})`. The read-only twin of a fork: the SAME nearest-snapshot +
        replay path `fork_branch` uses, into a scratch branch inside a transaction that is always
        rolled back. Nothing persists, and the result is exactly what a fork at `ref` would start
        from. Cost is a fork's: a replay from the nearest snapshot. An imported world has no
        snapshots before its import point, so there it can replay up to its whole history."""
        _check_sections(sections)
        async with self.pool.acquire() as conn:
            tx = conn.transaction()
            await tx.start()
            try:
                commit_id = await self._resolve_ref(conn, world_id, ref)
                scratch = new_id()
                await conn.execute(
                    "INSERT INTO branches (branch_id, world_id, name, head_commit, forked_from) "
                    "VALUES ($1, $2, $3, $4, $4)",
                    scratch,
                    world_id,
                    f"~state-at-{scratch}",
                    commit_id,
                )
                await self._materialize_into(conn, scratch, await self._ancestry(conn, commit_id))
                state = await self._query_sections(conn, [scratch], sections)
                return commit_id, state[scratch]
            finally:
                await tx.rollback()  # always: this read must leave no trace

    async def diff_branches(
        self, branch_a: str, branch_b: str, sections: list[str] | None = None
    ) -> dict[str, dict[str, list[dict[str, Any]]]]:
        """What differs between two branches, per section (docs/18 B5): {section: {added, removed,
        changed}} keyed by each section's PK — `added` = in B not A, `removed` = in A not B,
        `changed` = same PK, different non-key columns (each entry carries the B-side row). Sections
        default to the full projection catalog. Read-only; touches no events/replay."""
        sections = sections or list(_SNAPSHOT_TABLES)
        both = await self.query_across([branch_a, branch_b], sections)
        result: dict[str, dict[str, list[dict[str, Any]]]] = {}
        for section in sections:
            key_cols = _SECTION_KEYS[section]

            def _key(row: dict[str, Any]) -> tuple[Any, ...]:
                return tuple(row[c] for c in key_cols)  # noqa: B023 (key_cols is per-iteration)

            a_by = {_key(r): r for r in both[branch_a][section]}
            b_by = {_key(r): r for r in both[branch_b][section]}
            added = [b_by[k] for k in b_by if k not in a_by]
            removed = [a_by[k] for k in a_by if k not in b_by]
            ignored = _DIFF_IGNORED.get(section, ())

            def _content(row: dict[str, Any]) -> dict[str, Any]:
                return {c: v for c, v in row.items() if c not in ignored}  # noqa: B023

            changed = [
                b_by[k] for k in b_by if k in a_by and _content(b_by[k]) != _content(a_by[k])
            ]
            if added or removed or changed:
                result[section] = {"added": added, "removed": removed, "changed": changed}
        return result

    async def edges_from(self, branch_id: str, src: str) -> list[EdgeView]:
        async with self.pool.acquire() as conn:
            rows = await conn.fetch(
                "SELECT src, rel_type, dst, weight FROM proj_edges "
                "WHERE branch_id = $1 AND src = $2 ORDER BY rel_type, dst",
                branch_id,
                src,
            )
        return [EdgeView(**dict(r)) for r in rows]

    async def world_style(self, branch_id: str) -> tuple[str, dict[str, str]]:
        """The narrator style (tone, joined) + prompt-template overrides for a branch's world
        (docs/09), read from its WorldGenesis. ('', {}) for a world created without a pack."""
        async with self.pool.acquire() as conn:
            row = await conn.fetchrow(
                "SELECT e.payload FROM events e "
                "JOIN commits c ON c.commit_id = e.commit_id "
                "JOIN branches b ON b.world_id = c.world_id "
                "WHERE b.branch_id = $1 AND e.event_type = 'WorldGenesis' LIMIT 1",
                branch_id,
            )
        if row is None:
            return "", {}
        payload = row["payload"]
        return ", ".join(payload.get("tone", [])), payload.get("prompt_overrides", {})

    async def world_clock(self, branch_id: str) -> dict[str, Any]:
        async with self.pool.acquire() as conn:
            row = await conn.fetchrow(
                "SELECT e.payload FROM events e "
                "JOIN commits c ON c.commit_id = e.commit_id "
                "JOIN branches b ON b.world_id = c.world_id "
                "WHERE b.branch_id = $1 AND e.event_type = 'WorldGenesis' LIMIT 1",
                branch_id,
            )
        return (row["payload"].get("clock") or {}) if row is not None else {}

    async def world_characters(self, branch_id: str) -> list[dict[str, Any]]:
        """The player characters a branch's world suggests (D-113), from its WorldGenesis."""
        async with self.pool.acquire() as conn:
            row = await conn.fetchrow(
                "SELECT e.payload FROM events e "
                "JOIN commits c ON c.commit_id = e.commit_id "
                "JOIN branches b ON b.world_id = c.world_id "
                "WHERE b.branch_id = $1 AND e.event_type = 'WorldGenesis' LIMIT 1",
                branch_id,
            )
        return list(row["payload"].get("characters") or []) if row is not None else []

    async def world_starting_gear(self, branch_id: str) -> list[str | dict[str, Any]]:
        async with self.pool.acquire() as conn:
            row = await conn.fetchrow(
                "SELECT e.payload FROM events e "
                "JOIN commits c ON c.commit_id = e.commit_id "
                "JOIN branches b ON b.world_id = c.world_id "
                "WHERE b.branch_id = $1 AND e.event_type = 'WorldGenesis' LIMIT 1",
                branch_id,
            )
        return list(row["payload"].get("starting_gear") or []) if row is not None else []

    async def world_pacing(self, branch_id: str) -> dict[str, Any]:
        async with self.pool.acquire() as conn:
            row = await conn.fetchrow(
                "SELECT e.payload FROM events e "
                "JOIN commits c ON c.commit_id = e.commit_id "
                "JOIN branches b ON b.world_id = c.world_id "
                "WHERE b.branch_id = $1 AND e.event_type = 'WorldGenesis' LIMIT 1",
                branch_id,
            )
        return (row["payload"].get("pacing") or {}) if row is not None else {}

    async def world_rule_pack(self, branch_id: str) -> dict[str, Any]:
        """The branch's world's Reaction-Layer rule pack (docs/17), read inline from WorldGenesis.
        {} for a world with no rule pack."""
        async with self.pool.acquire() as conn:
            row = await conn.fetchrow(
                "SELECT e.payload FROM events e "
                "JOIN commits c ON c.commit_id = e.commit_id "
                "JOIN branches b ON b.world_id = c.world_id "
                "WHERE b.branch_id = $1 AND e.event_type = 'WorldGenesis' LIMIT 1",
                branch_id,
            )
        if row is None:
            return {}
        return row["payload"].get("rule_pack", {}) or {}

    async def world_ruleset(self, branch_id: str) -> RulesetPin:
        """The ruleset a branch's world declares — id, version and settings (D-62) — read from its
        WorldGenesis (docs/06). An empty pin for a world created without one → the registry
        default (uro-basic). A campaign started on the branch binds this, so the pack's ruleset
        and settings flow to play."""
        async with self.pool.acquire() as conn:
            row = await conn.fetchrow(
                "SELECT e.payload FROM events e "
                "JOIN commits c ON c.commit_id = e.commit_id "
                "JOIN branches b ON b.world_id = c.world_id "
                "WHERE b.branch_id = $1 AND e.event_type = 'WorldGenesis' LIMIT 1",
                branch_id,
            )
        if row is None:
            return RulesetPin()
        payload = row["payload"]
        return RulesetPin(
            id=payload.get("ruleset_id", ""),
            version=payload.get("ruleset_version", ""),
            config=payload.get("ruleset_config") or {},
        )

    async def inherited_ruleset_pin(self, branch_id: str) -> RulesetPin | None:
        """The ruleset a fork carries from the story it came from (D-112): the pin of the latest
        campaign started among the commits up to the branch's fork point, when it chose or
        inherited its own. None on a root branch, or when that story played its world's ruleset.
        A campaign started on the branch after the fork doesn't count: the story it came from is
        older."""
        async with self.pool.acquire() as conn:
            row = await conn.fetchrow(
                """
                WITH RECURSIVE chain AS (
                    SELECT c.commit_id, c.parent_id, c.depth
                    FROM branches b JOIN commits c ON c.commit_id = b.forked_from
                    WHERE b.branch_id = $1
                    UNION ALL
                    SELECT c.commit_id, c.parent_id, c.depth
                    FROM chain JOIN LATERAL (
                        SELECT * FROM commits WHERE commit_id = chain.parent_id OFFSET 0
                    ) c ON true
                )
                SELECT e.payload FROM events e JOIN chain ch ON e.commit_id = ch.commit_id
                WHERE e.event_type = 'CampaignStarted'
                ORDER BY ch.depth DESC, e.seq DESC LIMIT 1
                """,
                branch_id,
            )
        # the LATEST story before the fork is the one it came from: if that one played its world's
        # game, so does the fork, even when an older story had chosen its own (D-112 review)
        if row is None or not isinstance(row["payload"].get("ruleset_config"), dict):
            return None
        p = row["payload"]
        return RulesetPin(
            id=p.get("ruleset_id", ""),
            version=p.get("ruleset_version", ""),
            config=p.get("ruleset_config") or {},
        )

    async def character_frozen(self, branch_id: str, actor_id: str) -> str | None:
        """Why a player character's build can no longer change (D-112), or None while it can: it
        is open from its binding until the first beat on the branch after it, so the record never
        holds a character whose played turns used other numbers. An actor that had a sheet
        before it was bound (an adopted character) keeps that sheet."""
        async with self.pool.acquire() as conn:
            return await _character_frozen(conn, branch_id, actor_id)

    async def amend_character(
        self, branch_id: str, actor_id: str, events: list[DomainEvent], *, renames: bool = False
    ) -> Commit:
        """Commit a change to a player character's build (D-112) while it is still open: the branch
        is locked, the freeze checked and the events appended in one transaction, so a beat can't
        commit between the check and the change. A `ValueError` names why it's frozen."""
        async with self.pool.acquire() as conn, conn.transaction():
            await conn.execute("SELECT 1 FROM branches WHERE branch_id = $1 FOR UPDATE", branch_id)
            reason = await _character_frozen(conn, branch_id, actor_id, renames=renames)
            if reason is not None:
                raise ValueError(reason)
            return await self._append(conn, branch_id, events)

    async def open_encounters(
        self, branch_id: str
    ) -> list[tuple[dict[str, Any], list[dict[str, Any]]]]:
        """The fights still being played turn by turn on this branch (D-112), oldest first: each
        one's EncounterStarted payload and its log so far, in order: the payloads of its turns and
        of any combatant who joined later (an EncounterJoined payload carries `combatant`). On the
        branch's lineage, so a fork taken mid-fight carries them. Each fight is its own: one
        opening never hides another."""
        async with self.pool.acquire() as conn:
            return await _open_encounters(conn, branch_id)

    async def append_fight_beat(
        self, branch_id: str, encounter_id: str, turns_seen: int, events: list[DomainEvent]
    ) -> Commit:
        """Commit a fight turn's beat only if the fight is still open and still has exactly the
        `turns_seen` turns the beat played from (D-112 review): the branch is locked, the fight
        re-read and the events appended in one transaction, so two concurrent turns for one
        character can't both commit. A `ValueError` says the fight moved on."""
        async with self.pool.acquire() as conn, conn.transaction():
            await conn.execute("SELECT 1 FROM branches WHERE branch_id = $1 FOR UPDATE", branch_id)
            fights = {s["encounter_id"]: t for s, t in await _open_encounters(conn, branch_id)}
            if encounter_id not in fights or len(fights[encounter_id]) != turns_seen:
                raise ValueError("the fight moved on while the turn was played; choose again")
            return await self._append(conn, branch_id, events)

    async def amend_sheet(
        self, branch_id: str, actor_id: str, expected: dict[str, Any], events: list[DomainEvent]
    ) -> Commit:
        """Commit a change computed from a sheet only if the sheet is still `expected` (D-113: a
        player's answer to a pending choice): the branch is locked, the sheet compared and the
        events appended in one transaction, so two answers can't both spend one choice. A
        `ValueError` says the sheet changed; read it again."""
        async with self.pool.acquire() as conn, conn.transaction():
            await conn.execute("SELECT 1 FROM branches WHERE branch_id = $1 FOR UPDATE", branch_id)
            current = await conn.fetchval(
                "SELECT sheet FROM proj_sheets WHERE branch_id = $1 AND actor_id = $2",
                branch_id,
                actor_id,
            )
            if current != expected:
                raise ValueError("the character changed meanwhile; read it again")
            return await self._append(conn, branch_id, events)

    async def holdings(self, branch_id: str, owner_ref: str) -> list[dict[str, Any]]:
        """What an actor holds (D-112): each item's id, name and opaque data, by id."""
        async with self.pool.acquire() as conn:
            rows = await conn.fetch(
                "SELECT item_id, name, data, kind FROM proj_items "
                "WHERE branch_id = $1 AND owner_ref = $2 ORDER BY item_id",
                branch_id,
                owner_ref,
            )
        return [dict(r) for r in rows]

    async def actor_spec(self, branch_id: str, actor_id: str) -> tuple[dict[str, Any], str]:
        """The spec and threat word an actor carries (D-112) — what its sheet is built from the
        first time one is needed. ({}, "") for an actor with none, or not on the branch."""
        async with self.pool.acquire() as conn:
            row = await conn.fetchrow(
                "SELECT spec, threat FROM proj_actors WHERE branch_id = $1 AND actor_id = $2",
                branch_id,
                actor_id,
            )
        return (row["spec"] or {}, row["threat"]) if row else ({}, "")

    async def items_owned_by(self, branch_id: str, owner_ref: str) -> list[str]:
        """Item ids an actor owns (docs/02) — used to loot a defeated combatant."""
        async with self.pool.acquire() as conn:
            rows = await conn.fetch(
                "SELECT item_id FROM proj_items WHERE branch_id = $1 AND owner_ref = $2 "
                "ORDER BY item_id",
                branch_id,
                owner_ref,
            )
        return [r["item_id"] for r in rows]

    async def get_item(self, branch_id: str, item_id: str) -> dict[str, Any] | None:
        async with self.pool.acquire() as conn:
            row = await conn.fetchrow(
                "SELECT item_id, name, kind, owner_ref FROM proj_items "
                "WHERE branch_id = $1 AND item_id = $2",
                branch_id,
                item_id,
            )
        return dict(row) if row else None

    async def get_sheet(self, branch_id: str, actor_id: str) -> dict[str, Any] | None:
        """An actor's character sheet as a raw dict (docs/06, D-30). The store keeps it fully
        OPAQUE — the port fixes NO sheet shape; each ruleset owns both shape and semantics and
        validates the dict internally (uro_basic: abilities/hp/ac; uro_pbta: stats + a harm clock,
        no hp). Callers must not assume any field across rulesets."""
        async with self.pool.acquire() as conn:
            sheet = await conn.fetchval(
                "SELECT sheet FROM proj_sheets WHERE branch_id = $1 AND actor_id = $2",
                branch_id,
                actor_id,
            )
        return dict(sheet) if sheet is not None else None

    # --- branching internals ---

    @staticmethod
    async def _resolve_ref(conn: asyncpg.Connection, world_id: str, ref: str) -> str:
        marker = await conn.fetchval(
            "SELECT commit_id FROM markers WHERE world_id = $1 AND name = $2", world_id, ref
        )
        if marker is not None:
            return str(marker)
        commit = await conn.fetchval(
            "SELECT commit_id FROM commits WHERE commit_id = $1 AND world_id = $2", ref, world_id
        )
        if commit is not None:
            return str(commit)
        # A unique commit-id PREFIX. Ids are ULIDs (alphanumeric, case-insensitive), so nothing
        # else can be one. Their first 10 characters are a millisecond TIMESTAMP, so a short prefix
        # often matches every commit made in the same second: two matches raise, never a guess.
        if len(ref) >= 6 and ref.isalnum():
            rows = await conn.fetch(
                "SELECT commit_id FROM commits WHERE world_id = $1 AND commit_id LIKE $2 LIMIT 2",
                world_id,
                ref.upper() + "%",
            )
            if len(rows) == 1:
                return str(rows[0]["commit_id"])
            if rows:
                raise KeyError(f"commit prefix {ref!r} is ambiguous — use more characters")
        raise KeyError(f"no marker or commit {ref!r} in world {world_id!r}")

    @staticmethod
    async def _ancestry(conn: asyncpg.Connection, commit_id: str) -> list[asyncpg.Record]:
        """The commit and all its ancestors, genesis-first (ordered by depth)."""
        rows: list[asyncpg.Record] = await conn.fetch(
            """
            WITH RECURSIVE chain AS (
                SELECT commit_id, parent_id, depth FROM commits WHERE commit_id = $1
                UNION ALL
                SELECT c.commit_id, c.parent_id, c.depth
                FROM chain JOIN LATERAL (
                    SELECT * FROM commits WHERE commit_id = chain.parent_id OFFSET 0
                ) c ON true
            )
            SELECT commit_id, depth FROM chain ORDER BY depth ASC
            """,
            commit_id,
        )
        return rows

    async def rebuild_projections(self, world_id: str | None = None) -> dict[str, int]:
        """Rebuild every branch's projections from its history (D-102), for a world or the whole
        instance: the world's snapshots are dropped (a cache: one taken from rows a migration
        defaulted would carry them on), then each branch's rows are replayed from genesis — what a
        fork does, so the result is what any fork, replay or import shows. A maintenance step
        after a migration that adds a projection column (027: the thread counts); run it while
        the world isn't being played (each world's branches are locked while it runs)."""
        async with self.pool.acquire() as conn:
            worlds = (
                [world_id]
                if world_id is not None
                else [r["world_id"] for r in await conn.fetch("SELECT world_id FROM worlds")]
            )
        done = {"worlds": 0, "branches": 0, "snapshots_dropped": 0}
        for wid in worlds:
            async with self.pool.acquire() as conn, conn.transaction():
                branches = await conn.fetch(
                    "SELECT branch_id, head_commit FROM branches WHERE world_id = $1 FOR UPDATE",
                    wid,
                )
                dropped = await conn.execute(
                    "DELETE FROM snapshots WHERE commit_id IN "
                    "(SELECT commit_id FROM commits WHERE world_id = $1)",
                    wid,
                )
                done["snapshots_dropped"] += int(dropped.split()[-1])
                for b in branches:
                    for section in _SNAPSHOT_TABLES:
                        await conn.execute(
                            f"DELETE FROM proj_{section} WHERE branch_id = $1", b["branch_id"]
                        )
                    if b["head_commit"] is not None:
                        ancestry = await self._ancestry(conn, b["head_commit"])
                        await self._materialize_into(conn, b["branch_id"], ancestry)
                    done["branches"] += 1
            done["worlds"] += 1
        return done

    async def _materialize_into(
        self, conn: asyncpg.Connection, target_branch: str, ancestry: list[asyncpg.Record]
    ) -> int:
        """Build `target_branch`'s projection rows for state at the tip of `ancestry`:
        restore the nearest ancestor snapshot, then replay events after it. Returns the
        number of commits replayed (the replay window) — snapshots keep this bounded, so
        forking is O(window), not O(history). Caller must have created the empty branch."""
        ancestry_ids = [c["commit_id"] for c in ancestry]
        snap = await conn.fetchrow(
            "SELECT s.commit_id, s.state, c.depth "
            "FROM snapshots s JOIN commits c ON c.commit_id = s.commit_id "
            "WHERE s.commit_id = ANY($1::text[]) AND (s.state->>'v')::int >= $2 "
            "ORDER BY c.depth DESC LIMIT 1",
            ancestry_ids,
            SNAPSHOT_VERSION,  # an older snapshot lacks columns since added: replay instead
        )
        if snap is not None:
            await restore_snapshot(conn, target_branch, snap["state"])
            from_depth = snap["depth"]
        else:
            from_depth = -1
        replay_ids = [c["commit_id"] for c in ancestry if c["depth"] > from_depth]
        if replay_ids:
            rows = await conn.fetch(
                "SELECT e.event_type, e.payload FROM events e "
                "JOIN commits c ON c.commit_id = e.commit_id "
                "WHERE e.commit_id = ANY($1::text[]) ORDER BY c.depth ASC, e.seq ASC",
                replay_ids,
            )
            for r in rows:
                await apply_raw(conn, target_branch, r["event_type"], r["payload"])
        return len(replay_ids)

    async def _copy_memory(
        self, conn: asyncpg.Connection, target_branch: str, ancestry_ids: list[str]
    ) -> None:
        """Copy memory-index membership rows for the fork's ancestry to the new branch.
        Embeddings themselves live once (by content hash) and are never recomputed — only
        the lightweight pointer rows are duplicated (docs/07). DISTINCT dedups when the
        same commit's memory already exists on more than one source branch (fork of fork)."""
        rows = await conn.fetch(
            "SELECT DISTINCT ON (commit_id, content_hash) "
            "  commit_id, content_hash, kind, text, entity_refs "
            "FROM memory_index WHERE commit_id = ANY($1::text[]) "
            "ORDER BY commit_id, content_hash",
            ancestry_ids,
        )
        for r in rows:
            await conn.execute(
                "INSERT INTO memory_index "
                "(memory_id, branch_id, content_hash, kind, text, entity_refs, commit_id) "
                "VALUES ($1, $2, $3, $4, $5, $6, $7)",
                new_id(),
                target_branch,
                r["content_hash"],
                r["kind"],
                r["text"],
                r["entity_refs"],
                r["commit_id"],
            )

    async def _write_snapshot(
        self, conn: asyncpg.Connection, commit_id: str, branch_id: str
    ) -> None:
        """Capture `branch_id`'s current projection rows as the snapshot for `commit_id`.
        Only sound when `commit_id` is that branch's head (its rows == state there)."""
        blob = await snapshot_state(conn, branch_id)
        state_hash = hashlib.sha256(
            json.dumps(blob, sort_keys=True, default=str).encode("utf-8")
        ).hexdigest()
        await conn.execute(
            "INSERT INTO snapshots (commit_id, state_hash, state) VALUES ($1, $2, $3) "
            "ON CONFLICT (commit_id) DO UPDATE SET state = EXCLUDED.state, "
            "state_hash = EXCLUDED.state_hash WHERE (snapshots.state->>'v')::int < $4",
            commit_id,
            state_hash,
            blob,
            SNAPSHOT_VERSION,  # an older version is replaced; a current one stands
        )

    # --- metering (docs/07, D-14). Operational, prunable; not world truth. ---
    # Note: on EventStore for Phase 0's single store; splits into a UsageRecorder
    # port when the server lands (Phase 5).

    async def record_llm_call(self, call: LLMCall) -> None:
        async with self.pool.acquire() as conn, conn.transaction():
            # A call made for a branch that was removed meanwhile (D-99) is not kept: it holds the
            # response, and nothing could find it to remove it later.
            if (
                call.branch_id is not None
                and await conn.fetchval(
                    "SELECT 1 FROM branches WHERE branch_id = $1 FOR KEY SHARE", call.branch_id
                )
                is None
            ):
                return
            await conn.execute(
                "INSERT INTO llm_calls (call_id, stage_tag, model, prompt_hash, tokens_in, "
                "tokens_out, latency_ms, branch_id, world_id, response, error) "
                "VALUES ($1, $2, $3, $4, $5, $6, $7, $8, "
                "(SELECT world_id FROM branches WHERE branch_id = $8), $9, $10)",
                call.call_id,
                call.stage_tag,
                call.model,
                call.prompt_hash,
                call.tokens_in,
                call.tokens_out,
                call.latency_ms,
                call.branch_id,
                call.response,
                call.error,
            )

    @staticmethod
    def _call_filters(
        stage: str | None, world_id: str | None, branch_ids: list[str] | None
    ) -> tuple[str, list[Any]]:
        clauses: list[str] = []
        args: list[Any] = []
        for column, value in (("stage_tag", stage), ("world_id", world_id)):
            if value:
                args.append(value)
                clauses.append(f"{column} = ${len(args)}")
        if branch_ids is not None:
            args.append(branch_ids)
            clauses.append(f"branch_id = ANY(${len(args)}::text[])")
        return ("WHERE " + " AND ".join(clauses)) if clauses else "", args

    async def usage_by_stage(
        self,
        stage: str | None = None,
        *,
        world_id: str | None = None,
        branch_ids: list[str] | None = None,
    ) -> list[dict[str, Any]]:
        """Aggregate `llm_calls` by (stage_tag, model): count, token sums, avg latency (docs/07,
        D-14). Scoped to one `stage`, one world, and/or some branches (D-66: calls record the
        world and branch they served; older rows have neither). `model` may be NULL (the stub
        records none) — it groups as its own bucket. Read-only observability."""
        where, args = self._call_filters(stage, world_id, branch_ids)
        async with self.pool.acquire() as conn:
            rows = await conn.fetch(
                "SELECT stage_tag, model, count(*) AS calls, "
                "  coalesce(sum(tokens_in), 0) AS tokens_in, "
                "  coalesce(sum(tokens_out), 0) AS tokens_out, "
                "  round(avg(latency_ms))::int AS avg_latency_ms, "
                "  count(error) AS failed "
                f"FROM llm_calls {where} "
                "GROUP BY stage_tag, model ORDER BY stage_tag, model NULLS FIRST",
                *args,
            )
            return [dict(r) for r in rows]

    async def forget_llm_responses(self, older_than_days: int) -> int:
        if older_than_days < 0:
            raise ValueError("days must not be negative")
        async with self.pool.acquire() as conn:
            done = await conn.execute(
                "UPDATE llm_calls SET response = NULL WHERE response IS NOT NULL "
                "AND created_at < now() - make_interval(days => $1)",
                older_than_days,
            )
        return int(done.split()[-1])

    async def recent_llm_calls(
        self,
        *,
        stage: str | None = None,
        world_id: str | None = None,
        branch_ids: list[str] | None = None,
        limit: int = 20,
    ) -> list[dict[str, Any]]:
        """The most recent metered calls, newest first, each with its stored response (D-66) — how
        an operator reads what the extractor actually returned."""
        where, args = self._call_filters(stage, world_id, branch_ids)
        args.append(limit)
        async with self.pool.acquire() as conn:
            rows = await conn.fetch(
                "SELECT call_id, stage_tag, model, tokens_in, tokens_out, latency_ms, world_id, "
                f"branch_id, created_at, response, error FROM llm_calls {where} "
                f"ORDER BY created_at DESC, call_id DESC LIMIT ${len(args)}",
                *args,
            )
            return [dict(r) for r in rows]

    # --- projection queries (ProjectionQueries port; docs/02, 07) ---

    async def get_actor(self, branch_id: str, actor_id: str) -> ActorView | None:
        async with self.pool.acquire() as conn:
            row = await conn.fetchrow(
                "SELECT actor_id, name, tier, role, aliases, status FROM proj_actors "
                "WHERE branch_id = $1 AND actor_id = $2",
                branch_id,
                actor_id,
            )
        return ActorView(**dict(row)) if row else None

    async def find_actor_by_name(self, branch_id: str, name: str) -> ActorView | None:
        # Match on the CANONICAL form (lower, collapsed whitespace, leading article stripped) so
        # "woman" resolves to a prior "the woman" (mirrors extraction.canonical_name). An exact
        # case-insensitive name still wins the tiebreak over a canonical-only or alias match.
        def canon(col: str) -> str:
            # mirror extraction.canonical_name: lower → collapse+trim whitespace → strip article
            collapsed = f"btrim(regexp_replace(lower({col}), '\\s+', ' ', 'g'))"
            return f"regexp_replace({collapsed}, '^(the|a|an)\\s+', '')"

        async with self.pool.acquire() as conn:
            row = await conn.fetchrow(
                "SELECT actor_id, name, tier, role, aliases, status FROM proj_actors "
                f"WHERE branch_id = $1 AND ({canon('name')} = {canon('$2')} OR {canon('$2')} = "
                f"ANY(SELECT {canon('a')} FROM unnest(aliases) AS a)) "
                "ORDER BY (lower(name) = lower($2)) DESC, tier DESC, actor_id ASC LIMIT 1",
                branch_id,
                name,
            )
        return ActorView(**dict(row)) if row else None

    async def list_actors(self, branch_id: str) -> list[ActorView]:
        async with self.pool.acquire() as conn:
            rows = await conn.fetch(
                "SELECT actor_id, name, tier, role, aliases, status FROM proj_actors "
                "WHERE branch_id = $1 ORDER BY tier DESC, name ASC",
                branch_id,
            )
        return [ActorView(**dict(r)) for r in rows]

    async def get_claim(self, branch_id: str, claim_id: str) -> ClaimView | None:
        async with self.pool.acquire() as conn:
            row = await conn.fetchrow(
                "SELECT claim_id, statement, subject_refs, truth, origin, created_day "
                "FROM proj_claims "
                "WHERE branch_id = $1 AND claim_id = $2",
                branch_id,
                claim_id,
            )
        return ClaimView(**dict(row)) if row else None

    async def list_claims(self, branch_id: str) -> list[ClaimView]:
        async with self.pool.acquire() as conn:
            rows = await conn.fetch(
                "SELECT claim_id, statement, subject_refs, truth, origin, created_day "
                "FROM proj_claims "
                "WHERE branch_id = $1 ORDER BY claim_id",
                branch_id,
            )
        return [ClaimView(**dict(r)) for r in rows]

    async def recent_claims(
        self, branch_id: str, limit: int, *, exclude_origins: tuple[str, ...] = ()
    ) -> list[ClaimView]:
        # Walk back from the head through at most `_RECENT_COMMITS` commits — the branch's own
        # history, so a fork never sees a sibling's later claims. Excluded origins and repeat
        # recordings of one claim id (a replayed Chronicler bundle re-records its claims) are
        # dropped BEFORE the limit, so neither can crowd the window out (review).
        async with self.pool.acquire() as conn:
            rows = await conn.fetch(
                "WITH RECURSIVE chain AS ("
                "  SELECT c.commit_id, c.parent_id, c.depth, 1 AS n FROM commits c "
                "  JOIN branches b ON b.head_commit = c.commit_id WHERE b.branch_id = $1 "
                "  UNION ALL SELECT p.commit_id, p.parent_id, p.depth, ch.n + 1 FROM commits p "
                "  JOIN chain ch ON p.commit_id = ch.parent_id WHERE ch.n < $3), "
                "latest AS (SELECT DISTINCT ON (pc.claim_id) pc.claim_id, pc.statement, "
                "  pc.subject_refs, pc.truth, pc.origin, pc.created_day, ch.depth, e.seq "
                "  FROM chain ch "
                "  JOIN events e ON e.commit_id = ch.commit_id AND e.event_type = 'ClaimRecorded' "
                "  JOIN proj_claims pc ON pc.branch_id = $1 "
                "    AND pc.claim_id = e.payload->>'claim_id' "
                "  WHERE NOT (pc.origin = ANY($4::text[])) "
                "  ORDER BY pc.claim_id, ch.depth DESC, e.seq DESC) "
                "SELECT claim_id, statement, subject_refs, truth, origin, created_day FROM latest "
                "ORDER BY depth DESC, seq DESC LIMIT $2",
                branch_id,
                limit,
                _RECENT_COMMITS,
                list(exclude_origins),
            )
        return [ClaimView(**dict(r)) for r in rows]

    async def claims_about(self, branch_id: str, entity_ref: str) -> list[ClaimView]:
        async with self.pool.acquire() as conn:
            rows = await conn.fetch(
                "SELECT claim_id, statement, subject_refs, truth, origin, created_day "
                "FROM proj_claims "
                "WHERE branch_id = $1 AND subject_refs @> ARRAY[$2]::text[] "
                "ORDER BY claim_id",  # deterministic — recall/replay must be reproducible
                branch_id,
                entity_ref,
            )
        return [ClaimView(**dict(r)) for r in rows]

    async def beliefs_of(self, branch_id: str, actor_id: str) -> list[BeliefView]:
        async with self.pool.acquire() as conn:
            rows = await conn.fetch(
                "SELECT actor_id, claim_id, confidence, learned_from FROM proj_beliefs "
                "WHERE branch_id = $1 AND actor_id = $2 "
                "ORDER BY claim_id",  # deterministic — recall/replay must be reproducible
                branch_id,
                actor_id,
            )
        return [BeliefView(**dict(r)) for r in rows]

    async def fact_consistency(self, branch_id: str) -> tuple[int, int]:
        async with self.pool.acquire() as conn:
            row = await conn.fetchrow(
                # a narrator fact superseded by a change (D-70, truth=false) left the world
                # legitimately, so it counts neither way (review)
                "SELECT count(*) FILTER (WHERE truth = 'true') AS consistent, "
                "count(*) FILTER (WHERE truth <> 'false') AS total "
                "FROM proj_claims WHERE branch_id = $1 AND origin = 'narrator'",
                branch_id,
            )
        return (row["consistent"], row["total"])

    # --- semantic memory (VectorIndex port; docs/04, 07) ---

    async def add_memory(
        self,
        *,
        branch_id: str,
        commit_id: str,
        kind: str,
        text: str,
        vector: list[float],
        entity_refs: list[str],
        embed_text: str = "",
    ) -> None:
        # The hash of what was EMBEDDED, not of memory_index.text (D-75): two beats with the same
        # narration but different intents have different vectors, and must not share one.
        content_hash = hashlib.sha256((embed_text or text).encode("utf-8")).hexdigest()
        async with self.pool.acquire() as conn, conn.transaction():
            # A beat's memory lands after its commit; if the branch was removed meanwhile (D-99),
            # write nothing — its narration must not outlive the wipe. The share lock holds a
            # removal back until this transaction ends.
            if (
                await conn.fetchval(
                    "SELECT 1 FROM branches WHERE branch_id = $1 FOR KEY SHARE", branch_id
                )
                is None
            ):
                return
            await conn.execute(
                "INSERT INTO embeddings (content_hash, vector) VALUES ($1, $2::vector) "
                "ON CONFLICT (content_hash) DO NOTHING",  # a vector lives once
                content_hash,
                _vector_literal(vector),
            )
            await conn.execute(
                "INSERT INTO memory_index "
                "(memory_id, branch_id, content_hash, kind, text, entity_refs, commit_id) "
                "VALUES ($1, $2, $3, $4, $5, $6, $7)",
                new_id(),
                branch_id,
                content_hash,
                kind,
                text,
                entity_refs,
                commit_id,
            )

    async def reembed_memories(
        self,
        embed: Callable[[list[str]], Awaitable[list[list[float]]]],
        *,
        world_id: str | None = None,
        batch: int = 64,
    ) -> tuple[int, int]:
        """Re-embed every beat memory whose vector isn't of its current embed text (D-75: the
        beat's intent with its narration), on one world or all of them. Memories written before
        D-75, or imported from an older bundle, hold narration-only vectors; in an index that mixes
        both, recall of the old ones drops (measured: 16/21 against 18/21 narration-only and 20/21
        all re-embedded). Idempotent: a memory already embedded as its embed text is skipped, and
        forks that share a memory are embedded once; a failed batch leaves the earlier batches
        converted, and a rerun finishes the rest.

        `embed` must be the embedder the world is played with. A memory whose new vector has a
        different dimension from the one it has now is NOT rewritten — a branch with two dimensions
        can't be searched at all (review: a stub-played world re-embedded by the registry's model).
        Same dimension, different model can't be detected; that's the caller's to avoid. To move to
        another embedder, use `switch_embedder`. Returns (memory rows updated, memory rows skipped
        for a dimension mismatch)."""
        from uro_core.pipeline.recall import memory_embed_text

        async with self.pool.acquire() as conn:
            rows = await conn.fetch(
                "SELECT m.memory_id, m.content_hash, m.text, vector_dims(v.vector) AS dims, "
                "  (SELECT e.payload->>'intent_text' FROM events e WHERE e.commit_id = m.commit_id "
                "   AND e.event_type = 'BeatResolved' LIMIT 1) AS intent "
                "FROM memory_index m JOIN branches b ON b.branch_id = m.branch_id "
                "JOIN embeddings v ON v.content_hash = m.content_hash "
                "WHERE m.kind = 'beat' AND ($1::text IS NULL OR b.world_id = $1)",
                world_id,
            )
        # (embed text, the dimension its memories have now) → memory ids that need it
        todo: dict[tuple[str, int], list[str]] = {}
        for r in rows:
            text = memory_embed_text(r["intent"] or "", r["text"])
            if hashlib.sha256(text.encode("utf-8")).hexdigest() != r["content_hash"]:
                todo.setdefault((text, r["dims"]), []).append(r["memory_id"])
        keys = list(todo)
        updated = skipped = 0
        for i in range(0, len(keys), batch):
            chunk = keys[i : i + batch]
            vectors = await embed([text for text, _ in chunk])
            async with self.pool.acquire() as conn, conn.transaction():
                for (text, dims), vector in zip(chunk, vectors, strict=True):
                    if not vector or not any(vector):
                        continue  # nothing worth indexing; the old vector stays
                    if len(vector) != dims:
                        skipped += len(todo[(text, dims)])
                        continue
                    content_hash = hashlib.sha256(text.encode("utf-8")).hexdigest()
                    await conn.execute(
                        "INSERT INTO embeddings (content_hash, vector) VALUES ($1, $2::vector) "
                        "ON CONFLICT (content_hash) DO NOTHING",
                        content_hash,
                        _vector_literal(vector),
                    )
                    status = await conn.execute(
                        "UPDATE memory_index SET content_hash = $1 "
                        "WHERE memory_id = ANY($2::text[])",
                        content_hash,
                        todo[(text, dims)],
                    )
                    updated += int(status.split()[-1])
        return updated, skipped

    async def switch_embedder(
        self,
        embed: Callable[[list[str]], Awaitable[list[list[float]]]],
        *,
        batch: int = 64,
    ) -> int:
        """Re-embed EVERY memory with `embed`, whatever model or dimension it has now (D-164): what
        a deployment runs once after binding another embedder. Returns the memory rows moved.

        Always the whole database: a vector is stored once per text and shared by every world that
        holds it, so one world can't move alone. All or nothing: the vectors are fetched first and
        swapped in one transaction, since a half-moved index is worse than an old one. A memory
        written while the vectors were being fetched is fetched too, before anything is swapped.
        Vectors no memory points at are dropped, or a later beat with that text would be given the
        old model's (`add_memory` keeps a vector it already has)."""
        from uro_core.pipeline.recall import memory_embed_text

        async def texts(conn: asyncpg.Connection) -> dict[str, str]:
            """memory id → the text it is embedded as."""
            rows = await conn.fetch(
                "SELECT m.memory_id, m.kind, m.text, "
                "  (SELECT e.payload->>'intent_text' FROM events e WHERE e.commit_id = m.commit_id "
                "   AND e.event_type = 'BeatResolved' LIMIT 1) AS intent "
                "FROM memory_index m"
            )
            return {
                r["memory_id"]: memory_embed_text(
                    (r["intent"] or "") if r["kind"] == "beat" else "", r["text"]
                )
                for r in rows
            }

        vectors: dict[str, list[float]] = {}
        async with self.pool.acquire() as conn:
            wanted = await texts(conn)
        while True:
            missing = [t for t in dict.fromkeys(wanted.values()) if t not in vectors]
            for i in range(0, len(missing), batch):
                chunk = missing[i : i + batch]
                got = await embed(chunk)
                if len(got) != len(chunk) or not all(v and any(v) for v in got):
                    raise ValueError("the embedder returned no vector for a memory; nothing moved")
                vectors.update(zip(chunk, got, strict=True))
            if len({len(v) for v in vectors.values()}) > 1:
                raise ValueError("the embedder returned vectors of several sizes; nothing moved")
            async with self.pool.acquire() as conn, conn.transaction():
                # Writers wait, readers don't: nobody searches a half-moved index.
                await conn.execute(
                    "LOCK TABLE embeddings, memory_index IN SHARE ROW EXCLUSIVE MODE"
                )
                wanted = await texts(conn)
                if any(t not in vectors for t in wanted.values()):
                    continue  # a beat was told meanwhile: embed it as well, then try again
                hashes = {
                    t: hashlib.sha256(t.encode("utf-8")).hexdigest() for t in set(wanted.values())
                }
                await conn.executemany(
                    "INSERT INTO embeddings (content_hash, vector) VALUES ($1, $2::vector) "
                    "ON CONFLICT (content_hash) DO UPDATE SET vector = EXCLUDED.vector",
                    [(h, _vector_literal(vectors[t])) for t, h in hashes.items()],
                )
                await conn.executemany(
                    "UPDATE memory_index SET content_hash = $2 WHERE memory_id = $1",
                    [(m, hashes[t]) for m, t in wanted.items()],
                )
                await conn.execute(
                    "DELETE FROM embeddings e WHERE NOT EXISTS "
                    "(SELECT 1 FROM memory_index m WHERE m.content_hash = e.content_hash)"
                )
            return len(wanted)

    async def search(self, branch_id: str, vector: list[float], k: int) -> list[MemoryHit]:
        async with self.pool.acquire() as conn:
            rows = await conn.fetch(
                "SELECT m.text, m.kind, m.commit_id, m.entity_refs, "
                "       (e.vector <=> $2::vector) AS distance "
                "FROM memory_index m JOIN embeddings e ON e.content_hash = m.content_hash "
                "WHERE m.branch_id = $1 "
                "ORDER BY distance ASC, m.memory_id ASC LIMIT $3",  # memory_id: stable tiebreak
                branch_id,
                _vector_literal(vector),
                k,
            )
        return [MemoryHit(**dict(r)) for r in rows]

    # --- helpers ---

    @staticmethod
    async def _insert_events(
        conn: asyncpg.Connection, commit_id: str, events: list[DomainEvent]
    ) -> None:
        for seq, event in enumerate(events):
            await conn.execute(
                "INSERT INTO events (event_id, commit_id, seq, event_type, "
                "entity_refs, world_time, caused_by, payload) "
                "VALUES ($1, $2, $3, $4, $5, $6, $7, $8)",
                event.event_id,
                commit_id,
                seq,
                event.event_type,
                event.entity_refs,
                event.world_time.model_dump(),
                event.caused_by.model_dump(by_alias=True),  # history `pass` on the wire (docs/12)
                event.payload,
            )
