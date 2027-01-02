"""Phase 1 increment 3: semantic memory (pgvector) and semantic recall.

The stub embedder is a deterministic bag-of-words vectorizer, so a query sharing
words with a memory ranks it first — letting the "old memory resurfaces" behavior
be tested offline, not just the plumbing.
"""

import math
from collections.abc import AsyncIterator

import pytest
from uro_core.adapters.postgres.store import PostgresEventStore
from uro_core.domain.ids import new_id
from uro_core.errors import ProviderError
from uro_core.pipeline.engine import Engine
from uro_core.pipeline.recall import RecallBundle
from uro_core.providers.adapters.stub import hashing_embedding
from uro_core.providers.base import CompletionRequest
from uro_core.providers.router import ProviderRouter


class ScriptedProvider:
    """Fixed narration; queued extractor JSON; deterministic (hashing) embeddings."""

    def __init__(
        self, *, narration: str = "The fire crackles.", completions: list[str] | None = None
    ):
        self._narration = narration
        self._completions = list(completions or [])

    async def stream(self, req: CompletionRequest) -> AsyncIterator[str]:
        yield self._narration

    async def complete(self, req: CompletionRequest) -> str:
        return self._completions.pop(0) if self._completions else '{"actors": [], "claims": []}'

    async def embed(self, texts: list[str]) -> list[list[float]]:
        return [hashing_embedding(t) for t in texts]


class _WrongDimProvider(ScriptedProvider):
    async def embed(self, texts: list[str]) -> list[list[float]]:
        return [[0.1] * 8 for _ in texts]  # 8-dim vs stored 256-dim → search dim-mismatch


class _RaisingEmbedProvider(ScriptedProvider):
    async def embed(self, texts: list[str]) -> list[list[float]]:
        raise ProviderError("embedder is down")


async def _branch(store: PostgresEventStore) -> str:
    world = await store.create_world(f"test-{new_id()}")
    return world.main_branch_id


def _cosine(a: list[float], b: list[float]) -> float:
    return sum(x * y for x, y in zip(a, b, strict=True))  # both are L2-normalized


async def _recalled(engine: Engine, branch_id: str, intent: str) -> RecallBundle:
    """What a beat is told from: what the engine knows, and the older beats it searched for."""
    recall = await engine._recall(branch_id, intent)
    await engine._add_memories(branch_id, intent, recall)
    return recall


def test_hashing_embedding_is_deterministic_and_semantic() -> None:
    assert hashing_embedding("the Duke") == hashing_embedding("the Duke")  # deterministic
    dukes = _cosine(
        hashing_embedding("the Duke and his army"), hashing_embedding("the Duke's army")
    )
    cats = _cosine(
        hashing_embedding("the Duke and his army"), hashing_embedding("a cat by the fire")
    )
    assert dukes > cats  # shared words → higher similarity
    assert math.isclose(
        _cosine(hashing_embedding("x y"), hashing_embedding("x y")), 1.0, abs_tol=1e-6
    )


async def test_vector_search_finds_the_nearest_memory(store: PostgresEventStore) -> None:
    branch = await _branch(store)
    duke = "The Duke disbanded his army years ago."
    cat = "A cat sleeps by the tavern fire."
    for cid, text in [("c1", duke), ("c2", cat)]:
        await store.add_memory(
            branch_id=branch,
            commit_id=cid,
            kind="beat",
            text=text,
            vector=hashing_embedding(text),
            entity_refs=[],
        )
    hits = await store.search(
        branch, hashing_embedding("what became of the Duke and his army"), k=1
    )
    assert len(hits) == 1 and hits[0].text == duke


async def test_vector_search_is_branch_scoped(store: PostgresEventStore) -> None:
    b1, b2 = await _branch(store), await _branch(store)
    text = "A secret about the vault under the chapel."
    await store.add_memory(
        branch_id=b1,
        commit_id="c",
        kind="beat",
        text=text,
        vector=hashing_embedding(text),
        entity_refs=[],
    )
    query = hashing_embedding("the vault secret")
    assert await store.search(b2, query, k=5) == []  # another branch can't see it
    assert len(await store.search(b1, query, k=5)) == 1


async def test_vectors_are_deduplicated_by_content(store: PostgresEventStore) -> None:
    branch = await _branch(store)
    text = "The same remembered line."
    for cid in ("c1", "c2"):
        await store.add_memory(
            branch_id=branch,
            commit_id=cid,
            kind="beat",
            text=text,
            vector=hashing_embedding(text),
            entity_refs=[],
        )
    async with store.pool.acquire() as conn:
        # scope to this branch — the embeddings table is global and shared across tests.
        n_distinct_vectors = await conn.fetchval(
            "SELECT count(DISTINCT content_hash) FROM memory_index WHERE branch_id = $1", branch
        )
        n_memories = await conn.fetchval(
            "SELECT count(*) FROM memory_index WHERE branch_id = $1", branch
        )
    assert n_distinct_vectors == 1 and n_memories == 2  # one vector, two membership rows


async def test_engine_beat_becomes_a_searchable_memory(store: PostgresEventStore) -> None:
    world = await store.create_world(f"test-{new_id()}")
    campaign = await store.create_campaign(world.world_id, world.main_branch_id)
    provider = ScriptedProvider(
        narration="The blacksmith forged a silver key for the north tower.",
        completions=['{"actors": [], "claims": []}'],
    )
    engine = Engine(store, ProviderRouter(bindings={}, default=provider))
    await engine.run_beat(campaign, "player-1", "I visit the blacksmith")

    hits = await store.search(campaign.branch_id, hashing_embedding("silver key blacksmith"), k=5)
    assert any("silver key" in h.text for h in hits)


async def test_recall_resurfaces_an_old_memory_out_of_window(store: PostgresEventStore) -> None:
    # The Phase-1 acceptance half: a memory far outside the recency window resurfaces
    # when the current intent is thematically related.
    world = await store.create_world(f"test-{new_id()}")
    campaign = await store.create_campaign(world.world_id, world.main_branch_id)
    branch = campaign.branch_id
    old = "The oracle warned of a great flood in the third season of drought."
    await store.add_memory(
        branch_id=branch,
        commit_id="c-old",
        kind="beat",
        text=old,
        vector=hashing_embedding(old),
        entity_refs=[],
    )
    engine = Engine(
        store,
        ProviderRouter(
            bindings={}, default=ScriptedProvider(completions=['{"actors":[],"claims":[]}'])
        ),
    )
    recall = await _recalled(engine, branch, "remind me about the oracle's flood prophecy")
    assert old in recall.memories


def _engine(store: PostgresEventStore, provider: ScriptedProvider) -> Engine:
    return Engine(store, ProviderRouter(bindings={}, default=provider))


async def test_recall_skips_zero_norm_query(store: PostgresEventStore) -> None:
    # A punctuation-only intent embeds to a zero vector; recall must return nothing
    # rather than let a NaN cosine inject arbitrary memories (review Phase-1.3).
    world = await store.create_world(f"test-{new_id()}")
    branch = world.main_branch_id
    m = "The oracle spoke of a coming flood."
    await store.add_memory(
        branch_id=branch,
        commit_id="c",
        kind="beat",
        text=m,
        vector=hashing_embedding(m),
        entity_refs=[],
    )
    engine = _engine(store, ScriptedProvider(completions=['{"actors":[],"claims":[]}']))
    recall = await _recalled(engine, branch, "???")  # no [a-z0-9] tokens → zero vector
    assert recall.memories == []


async def test_beat_survives_search_dimension_mismatch(store: PostgresEventStore) -> None:
    # A memory stored at 256-dim + an embedder producing 8-dim → the vector search errors;
    # the beat must degrade to structured-only recall, not crash (review Phase-1.3).
    world = await store.create_world(f"test-{new_id()}")
    campaign = await store.create_campaign(world.world_id, world.main_branch_id)
    m = "The blacksmith forged a silver key."
    await store.add_memory(
        branch_id=campaign.branch_id,
        commit_id="c",
        kind="beat",
        text=m,
        vector=hashing_embedding(m),
        entity_refs=[],
    )
    engine = _engine(store, _WrongDimProvider(narration="A quiet night falls."))
    result = await engine.run_beat(campaign, "player-1", "I look around")  # must not raise
    assert result.commit_id


async def test_beat_commits_even_if_embedder_raises(store: PostgresEventStore) -> None:
    world = await store.create_world(f"test-{new_id()}")
    campaign = await store.create_campaign(world.world_id, world.main_branch_id)
    engine = _engine(store, _RaisingEmbedProvider(narration="The cat stirs."))
    result = await engine.run_beat(campaign, "player-1", "I wait by the fire")
    assert result.commit_id  # beat committed despite embed failures in recall AND memory-write
    assert len(await store.recent_beats(campaign.branch_id, 5)) == 1


async def test_recall_deduplicates_identical_memories(store: PostgresEventStore) -> None:
    world = await store.create_world(f"test-{new_id()}")
    branch = world.main_branch_id
    m = "A distinctive omen concerning the red comet."
    for cid in ("c1", "c2"):
        await store.add_memory(
            branch_id=branch,
            commit_id=cid,
            kind="beat",
            text=m,
            vector=hashing_embedding(m),
            entity_refs=[],
        )
    engine = _engine(store, ScriptedProvider(completions=['{"actors":[],"claims":[]}']))
    recall = await _recalled(engine, branch, "tell me about the red comet omen")
    assert recall.memories.count(m) == 1  # two membership rows, one recall line


class _CyclingProvider(ScriptedProvider):
    """A different narration each beat, in order."""

    def __init__(self, narrations: list[str]):
        super().__init__(completions=[])
        self._queue = list(narrations)

    async def stream(self, req: CompletionRequest) -> AsyncIterator[str]:
        yield self._queue.pop(0)


async def test_a_word_only_the_intent_said_recalls_the_beat(store: PostgresEventStore) -> None:
    # D-75, measured live: the player said "afraid of deep water", the narration only "Fear keeps
    # a man breathing" — a later "deep water" callback ranked that beat 37th. A beat is now
    # embedded with its intent, and still shown as its narration alone.
    world = await store.create_world(f"test-{new_id()}")
    campaign = await store.create_campaign(world.world_id, world.main_branch_id)
    fear = "Old Weck nods slowly. Fear keeps a man breathing, he says."
    # 12 later beats: 8 fill the recency window, 4 stay older rivals for the 4 memory slots. Each
    # shares "still" with the callback, so the fear beat beats them only through its intent.
    filler = [f"You still walk the market stalls, row {i}." for i in range(12)]
    engine = _engine(store, _CyclingProvider([fear, *filler]))
    await engine.run_beat(campaign, "player-1", "I admit I am afraid of deep water")
    for i in range(12):
        await engine.run_beat(campaign, "player-1", f"I keep walking, stall {i}")
    recall = await _recalled(engine, campaign.branch_id, "deep water still frightens me")
    assert fear in recall.memories  # found through the intent's words
    assert not any(m.startswith("Player:") for m in recall.memories)  # shown as narration only


async def test_one_narration_with_two_intents_keeps_two_vectors(store: PostgresEventStore) -> None:
    import hashlib

    from uro_core.pipeline.recall import memory_embed_text

    branch = await _branch(store)
    narration = "The door opens."
    for cid, intent in (("c1", "I knock"), ("c2", "I kick the door")):
        embed = memory_embed_text(intent, narration)
        await store.add_memory(
            branch_id=branch,
            commit_id=cid,
            kind="beat",
            text=narration,
            vector=hashing_embedding(embed),
            entity_refs=[],
            embed_text=embed,
        )
    async with store.pool.acquire() as conn:
        hashes = {
            r["content_hash"]
            for r in await conn.fetch(
                "SELECT content_hash FROM memory_index WHERE branch_id = $1", branch
            )
        }
    assert len(hashes) == 2  # the first vector would otherwise be reused for both
    assert memory_embed_text("  ", narration) == narration  # no intent: embedded as before
    assert hashlib.sha256(narration.encode()).hexdigest() not in hashes


async def test_recent_beats_never_starve_the_memory_slots(store: PostgresEventStore) -> None:
    # D-75 (found by the OQ-3 design pass): search took the top k, THEN dropped the beats still in
    # the recency window, so mid-scene recall delivered 0-2 old memories instead of 4 (measured).
    from uro_core.domain.events import beat_resolved

    branch = await _branch(store)
    for i in range(4):  # old memories, out of the window, moderately like the query
        old = f"An old tale of the harbor lantern, number {i}."
        await store.add_memory(
            branch_id=branch,
            commit_id=f"old-{i}",
            kind="beat",
            text=old,
            vector=hashing_embedding(old),
            entity_refs=[],
        )
    for i in range(8):  # the recency window: nearer the query than any old memory
        narration = f"The harbor lantern burns, the harbor lantern sways {i}."
        commit = await store.append_beat(
            branch,
            [
                beat_resolved(
                    beat_id=f"b{i}", participant_id="p", intent_text="x", narration=narration
                )
            ],
        )
        await store.add_memory(
            branch_id=branch,
            commit_id=commit.commit_id,
            kind="beat",
            text=narration,
            vector=hashing_embedding(narration),
            entity_refs=[],
        )
    engine = _engine(store, ScriptedProvider())
    recall = await _recalled(engine, branch, "the harbor lantern")
    assert len(recall.memories) == 4 and all(m.startswith("An old tale") for m in recall.memories)


async def test_reembed_moves_old_memories_to_the_intent_vector(store: PostgresEventStore) -> None:
    # D-75: memories written before it hold narration-only vectors; `uro memory reembed` moves
    # them (a mixed index recalls the old ones worse), once, and leaves the shown text alone.
    import hashlib

    from uro_core.domain.events import beat_resolved
    from uro_core.pipeline.recall import memory_embed_text

    world = await store.create_world(f"test-{new_id()}")
    other = await store.create_world(f"test-{new_id()}")
    narration = "Old Weck nods. Fear keeps a man breathing."
    for w in (world, other):
        commit = await store.append_beat(
            w.main_branch_id,
            [
                beat_resolved(
                    beat_id="b1",
                    participant_id="p",
                    intent_text="I admit my fear",
                    narration=narration,
                )
            ],
        )
        await store.add_memory(  # the pre-D-75 way: narration only
            branch_id=w.main_branch_id,
            commit_id=commit.commit_id,
            kind="beat",
            text=narration,
            vector=hashing_embedding(narration),
            entity_refs=[],
        )

    async def embed(texts: list[str]) -> list[list[float]]:
        return [hashing_embedding(t) for t in texts]

    assert await store.reembed_memories(embed, world_id=world.world_id) == (1, 0)  # this world
    assert await store.reembed_memories(embed, world_id=world.world_id) == (0, 0)  # idempotent
    want = hashlib.sha256(memory_embed_text("I admit my fear", narration).encode()).hexdigest()
    async with store.pool.acquire() as conn:
        rows = {
            r["branch_id"]: (r["content_hash"], r["text"])
            for r in await conn.fetch(
                "SELECT branch_id, content_hash, text FROM memory_index WHERE branch_id = ANY($1)",
                [world.main_branch_id, other.main_branch_id],
            )
        }
    assert rows[world.main_branch_id] == (want, narration)  # new vector, same shown text
    assert rows[other.main_branch_id][0] != want  # the other world was left alone


async def test_reembed_never_mixes_two_dimensions_on_a_branch(store: PostgresEventStore) -> None:
    # Review: the registry's embedder re-embedding a world played with another one (a stub world's
    # 256-dim vectors replaced by 3072-dim ones) leaves a branch that can't be searched at all.
    from uro_core.domain.events import beat_resolved

    world = await store.create_world(f"test-{new_id()}")
    narration = f"The tide comes in at {new_id()}."  # vectors are shared by text across worlds
    commit = await store.append_beat(
        world.main_branch_id,
        [beat_resolved(beat_id="b", participant_id="p", intent_text="I wait", narration=narration)],
    )
    await store.add_memory(
        branch_id=world.main_branch_id,
        commit_id=commit.commit_id,
        kind="beat",
        text=narration,
        vector=[0.5] * 8,  # embedded by some 8-dimension model
        entity_refs=[],
    )

    async def other_model(texts: list[str]) -> list[list[float]]:
        return [hashing_embedding(t) for t in texts]  # 256 dimensions

    assert await store.reembed_memories(other_model, world_id=world.world_id) == (0, 1)
    hits = await store.search(world.main_branch_id, [0.5] * 8, 4)  # still searchable as before
    assert [h.text for h in hits] == [narration]


async def _remembered(
    store: PostgresEventStore, intent: str, narration: str, vector: list[float]
) -> str:
    """A world with one beat remembered as the engine does it; its main branch."""
    from uro_core.domain.events import beat_resolved
    from uro_core.pipeline.recall import memory_embed_text

    world = await store.create_world(f"test-{new_id()}")
    commit = await store.append_beat(
        world.main_branch_id,
        [beat_resolved(beat_id="b", participant_id="p", intent_text=intent, narration=narration)],
    )
    await store.add_memory(
        branch_id=world.main_branch_id,
        commit_id=commit.commit_id,
        kind="beat",
        text=narration,
        vector=vector,
        entity_refs=[],
        embed_text=memory_embed_text(intent, narration),
    )
    return world.main_branch_id


async def _vectors(store: PostgresEventStore, branches: list[str]) -> list[list[float]]:
    async with store.pool.acquire() as conn:
        rows = await conn.fetch(
            "SELECT v.vector::text AS v FROM memory_index m "
            "JOIN embeddings v ON v.content_hash = m.content_hash WHERE m.branch_id = ANY($1)",
            branches,
        )
    return [[float(x) for x in r["v"].strip("[]").split(",")] for r in rows]


@pytest.mark.parametrize("dims", [8, 256])  # another size, and another model of the same size
async def test_switching_the_embedder_moves_every_memory(
    store: PostgresEventStore, dims: int
) -> None:
    # D-164: `reembed` skips a memory of another dimension and can't see another model of the same
    # one, so a deployment that changed its embedder lost recall of everything told before.
    from uro_core.pipeline.recall import memory_embed_text

    told = f"The tide comes in at {new_id()}."
    old = [0.5] * dims
    a = await _remembered(store, "I wait", told, old)
    b = await _remembered(store, "I wait", told, old)  # the same text: one vector for two worlds
    gone = f"Nobody remembers {new_id()}."
    async with store.pool.acquire() as conn:  # a vector left with no memory
        await conn.execute(
            "INSERT INTO embeddings (content_hash, vector) "
            "VALUES (encode(sha256(convert_to($1, 'UTF8')), 'hex'), $2::vector)",
            gone,
            str(old),
        )

    async def embed(texts: list[str]) -> list[list[float]]:
        return [hashing_embedding(t) for t in texts]

    assert await store.switch_embedder(embed) >= 2
    want = hashing_embedding(memory_embed_text("I wait", told))
    got = await _vectors(store, [a, b])
    assert len(got) == 2
    assert all(v == pytest.approx(want, abs=1e-5) for v in got)
    hits = await store.search(a, want, 4)
    assert [h.text for h in hits] == [told]  # shown as before, without the intent
    # a later beat with the orphan's text gets the new model's vector, not the one left behind
    c = await _remembered(store, "", gone, hashing_embedding(gone))
    assert (await _vectors(store, [c]))[0] == pytest.approx(hashing_embedding(gone), abs=1e-5)


async def test_a_failed_switch_moves_nothing(store: PostgresEventStore) -> None:
    old = [0.5] * 8
    branches = [await _remembered(store, "I wait", f"Dusk {new_id()}.", old) for _ in range(3)]
    calls = 0

    async def dies(texts: list[str]) -> list[list[float]]:
        nonlocal calls
        calls += 1
        if calls > 1:
            raise ProviderError("embedder is down")
        return [hashing_embedding(t) for t in texts]

    async def empty(texts: list[str]) -> list[list[float]]:
        return [[] for _ in texts]

    with pytest.raises(ProviderError):
        await store.switch_embedder(dies, batch=1)
    with pytest.raises(ValueError, match="nothing moved"):
        await store.switch_embedder(empty)
    assert await _vectors(store, branches) == [old] * 3


async def test_a_beat_told_during_a_switch_is_moved_too(store: PostgresEventStore) -> None:
    old = [0.5] * 8
    first = await _remembered(store, "I wait", f"Dusk {new_id()}.", old)
    late: list[str] = []

    async def embed(texts: list[str]) -> list[list[float]]:
        if not late:  # a server still on the old embedder saves a turn meanwhile
            late.append(await _remembered(store, "I go", f"Dawn {new_id()}.", old))
        return [hashing_embedding(t) for t in texts]

    await store.switch_embedder(embed)
    assert {len(v) for v in await _vectors(store, [first, *late])} == {256}


async def test_semantic_k_zero_turns_semantic_recall_off(store: PostgresEventStore) -> None:
    # Review: the over-fetch (k + recency window) let memories through when k was 0.
    branch = await _branch(store)
    old = "The oracle warned of a great flood in the third season of drought."
    await store.add_memory(
        branch_id=branch,
        commit_id="c-old",
        kind="beat",
        text=old,
        vector=hashing_embedding(old),
        entity_refs=[],
    )
    from uro_core.domain.events import beat_resolved

    for i in range(3):  # recent beats: the over-fetch asks for k + their count
        await store.append_beat(
            branch,
            [
                beat_resolved(
                    beat_id=f"b{i}", participant_id="p", intent_text="x", narration=f"n{i}"
                )
            ],
        )
    engine = Engine(store, ProviderRouter(bindings={}, default=ScriptedProvider()), semantic_k=0)
    assert (await _recalled(engine, branch, "the oracle's flood")).memories == []
