# 07 — Persistence and Events

Decision on record: **Postgres as the single storage system for the MVP**, behind ports. Three databases on day one of an immature engine is how PoCs die; Postgres covers relational + vector + graph-enough, runs identically in local Docker and any managed cloud (the owner's "local and live parity" requirement), and every specialized store remains a later adapter swap.

## One database, three roles

| Role | MVP implementation | Swap-to later (same port) | Trigger to swap |
|---|---|---|---|
| Relational / event store | Postgres tables | — (Postgres stays) | — |
| Vector memory | **pgvector** extension | Qdrant (also local-Docker + cloud) | corpus ≫ 1M embeddings or recall latency hurts |
| Graph | **edge table** + recursive CTEs | Neo4j (Docker + Aura) or Apache AGE in-place | multi-hop traversals become hot/unwritable as SQL |

Ports (built so far: `EventStore`, `ProjectionQueries`, `VectorIndex`; planned: `GraphQueries`, `BlobStore`) — core code never imports psycopg/SQLAlchemy directly. A SQLite adapter was considered for zero-dep local mode and rejected (pgvector/JSONB divergence would make "local" a different engine than "live"); local = `docker compose up postgres`.

## Schema sketch (timeline core)

```sql
-- append-only; NEVER updated or deleted. Canonical event types: 12-event-catalog.md
CREATE TABLE events (
  event_id    TEXT PRIMARY KEY,          -- ULID
  commit_id   TEXT NOT NULL REFERENCES commits(commit_id),
  seq         INT  NOT NULL,             -- order within commit
  event_type  TEXT NOT NULL,             -- 'ClaimRecorded', 'ActorPromoted', ...
  entity_refs TEXT[] NOT NULL,           -- touched entity ids (index for recall)
  world_time  JSONB NOT NULL,            -- in-fiction time (calendar model: OQ-5)
  caused_by   JSONB NOT NULL,            -- player action | agenda | history | system
  payload     JSONB NOT NULL
);

CREATE TABLE commits (
  commit_id   TEXT PRIMARY KEY,
  world_id    TEXT NOT NULL,
  parent_id   TEXT REFERENCES commits(commit_id),   -- NULL = world genesis
  commit_hash TEXT NOT NULL,             -- h(parent_hash, canonical(events)); `uro world verify`
  hash_version SMALLINT NOT NULL,        -- 2 since D-138; 1 can't be recomputed
  created_at  TIMESTAMPTZ NOT NULL
);

CREATE TABLE branches (
  branch_id TEXT PRIMARY KEY, world_id TEXT NOT NULL,
  name TEXT NOT NULL, head_commit TEXT NOT NULL REFERENCES commits(commit_id),
  forked_from TEXT REFERENCES commits(commit_id)
);
-- markers: named commits. snapshots: (commit_id, state_hash, state blob) every N commits + at markers.
-- state_hash makes each snapshot blob tamper-evident on its own and lets a snapshot-rooted
-- branch export carry a trust anchor (see Export packs).
```

Projections are rebuildable caches keyed by branch (current-state tables are per-branch), versioned by projector code hash so schema evolution = replay, not migration surgery on truth. **Built so far** (Phase 1–5): `actors` (incl. an `alive|dead` status, migration 012), `places`, `claims`, `beliefs`, `pcs` (per-branch PC-binding), `sheets`, `items` (Phase 3), `factions`, `edges`, `threads` (Phase 4 — migrations 010/011). These are all rebuilt by REPLAY (the projector's handlers). `memory_index` is the one exception — it is written by the `add_memory` port during live beats (it needs the non-deterministic embedder), so replay cannot reconstruct it: instead it is **copied on fork** and **carried in the export bundle** (with its content-hash-shared `embeddings`), so a forked or imported world keeps its long-range recall. **Planned** as later phases need them: `chronicle`, `entity_index`. The shipped `edges` table is CURRENT-STATE — `(branch_id, src, rel_type, dst, weight, attrs)`, keyed by `(branch_id, src, rel_type, dst)`; the fuller design adds per-commit validity (`valid_from_commit`, `valid_to_commit`) for "relations at commit X" — **deferred** (copy-on-fork already materializes current state per branch). The shipped read port is `ProjectionQueries`: `(branch_id, entity_id)` **branch-current-state** methods (`get_actor`, `get_place`, `is_pc`, …); point-in-time state is reached by *forking* (nearest snapshot + replay into a new branch, `fork_branch`), not a commit-addressed read. A `state_at(branch, commit)`-shaped port with a copy-on-write adapter behind it remains the intended seam — so core needn't bake in branch-locality — but is not built yet.

**Entity resolution — two layers.** *Shipped:* the gauntlet resolves on **canonical** name/alias — case-folded, whitespace-collapsed, and leading article stripped (`extraction.canonical_name`, mirrored in `find_actor_by_name`) — so an actor extracted as "the woman" and later mentioned as "woman" (or "The Duke"/"the Duke") resolves to ONE entity instead of splitting (a real duplication a live model produces). *Shipped (D-56), the second layer:* a **deterministic partial-name** match — a mention with no exact match ("Aldren", "Captain Tobin", "the Veyrs") links to the ONE known actor/place/faction whose distinctive name words CONTAIN it — subset only, a conflicting title or an actor possessive never links (D-58) — if their factions agree (D-50; a place no longer counts, D-68); an actor link records an `EntityAliasAdded` (projected into `proj_actors.aliases`, so recall finds the actor by it too). The planned **embedding** `entity_index` was measured instead of built and rejected: name embeddings can't separate variants from near-names (details in `13`). No embedding corpus, nothing to copy on fork.

**Fork semantics — copy-on-fork (D-20).** Creating a branch materializes the new branch's projection rows from the nearest snapshot + replay: a bounded copy, no copy-on-write cleverness. At PoC scale, paying one projection build per fork is the honest price for keeping every query simple and branch-local. Embeddings are the deliberate exception: vectors live exactly once in `embeddings(content_hash, vector)`, and only lightweight `memory_index(branch_id, content_hash, entity_refs, commit_id)` membership rows are copied. Forking never re-embeds anything, and semantic recall stays a plain branch-filtered pgvector query — instead of a commit-ancestry reachability check that no vector index can serve.

Also stored: `llm_calls` (prompt hash, model, latency, stage tag, the token counts its adapter reported, the world and branch it served, a structured call's full response, and for a failed call why it failed (exception types and HTTP status, never the exception text, migration 025) — D-66, powers usage metering and `uro calls`; narration isn't stored again, and recorded-response replay isn't built; **prunable**, never part of world truth) and `probe_reports`.

## Events in motion (bus)

**As built (honest):** projections are updated by the projector **inline, in the same transaction as the commit** (`store._append` → `apply_event`) — the rebuild-by-replay invariant holds and nothing races, and there is **no async event bus** (the MVP sketch below; NOT built) — the transactional `outbox` table DID ship later (D-57, next paragraph). Live streaming to clients is the server's per-connection `SessionHub` fan-out, not an outbox relay.

*Built (D-57):* a transactional **outbox** (migration 023) — every commit the engine makes (a beat, a campaign start, a time-skip, a reaction, a world's genesis) writes one `outbox` row in the commit's own transaction, so a commit is published iff it exists. A relay (`uro_core.outbox.relay_outbox`, CLI `uro outbox relay`) drains pending rows behind the `OutboxPublisher` port — to **NATS JetStream** (`adapters/nats`, `uro-core[nats]`; subject `uro.<world>.<branch>`, `Nats-Msg-Id` = commit id so a retry is deduplicated server-side) or to in-process subscribers (`InProcessPublisher`, the in-process bus in miniature). Delivery is at-least-once (`FOR UPDATE SKIP LOCKED` keeps concurrent relays from double-publishing; a failed publish rolls its batch back to pending); ordering: commits on ONE branch are serialized (the branch row is locked), so a single relay publishes each branch in commit order; there is NO global order across branches — `seq` is allocated when a commit's transaction inserts its row, not when it commits — and several relays can interleave even one branch. Commits made before migration 023 on an upgraded database are not backfilled (like `import_world` history). The outbox is operational, not world truth — off the branch axis, never forked or exported; `import_world` doesn't backfill it. **Consumed by `uro serve --nats` (D-67):** each server subscribes to `<prefix>.>` and pushes every commit on a live campaign's branch to its WebSocket clients, so a beat played through the CLI, another server, or an embedder appears live. The push carries only the commit's coordinates and its beats' narration, never raw events (D-45). The NATS message is only a notification: the server pushes a commit only if its own `outbox` has the row, takes the branch from that row, and builds the push from the stored events, so a forged message pushes nothing. The subscription is live, not durable: a server that's down misses commits, and its clients refetch state on reconnect. Redis Streams stays an unbuilt alternative behind the same port (Kafka is overkill, D-13).

## Export packs (the sharing primitive)

Platforms build community features; the engine makes state **portable**:

- `uro export world W` → archive: world pack (definition) + full event log + markers + manifest with hash chain. Verifiable, importable on any Uro instance.
- `uro export branch B [--at COMMIT]` → snapshot-rooted variant: materialized state at a commit + events since — lets someone share "my world as of the meteor" without their full history.
- Campaign exports include the chronicle projection rendered to markdown (human-readable session/story log — what a platform would publish; what the report called "Story Log Publishing").
- Excluded always: credentials, `llm_calls`, anything session/user-scoped.

Import validates schema versions and replays. Hash verification depends on the export shape: a **full world pack** chain-verifies event-by-event back to genesis. A **snapshot-rooted branch pack** can only chain-verify the events *after* its root; the root state blob is a **trust anchor** whose `state_hash` the manifest records (so tampering is detectable) — but its provenance back to genesis is intentionally not exported. That is the whole point of sharing "my world as of the meteor" without the full history; the honesty is in saying so, not in pretending the chain reaches genesis. Fork-on-import is the default (imported state becomes a new branch root) so imports never mutate existing timelines.

## Data privacy commitments (engine-owned)

- Credentials: encrypted at rest, excluded from exports/logs (see `04-llm-integration.md`).
- Story content: lives only in this database and in requests to explicitly-bound model endpoints; no telemetry.
- Wipe (planned, NOT built): a `uro world delete` that hard-deletes the world's events, projections, embeddings, and llm_calls — the privacy commitment; no such command ships yet.
