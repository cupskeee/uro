"""A commit's hash can be recomputed from what is stored (D-138)."""

from uro_core.adapters.postgres.store import PostgresEventStore
from uro_core.domain.events import CausedBy, DomainEvent, claim_recorded, sheet_updated
from uro_core.domain.hashing import canonical_event, compute_commit_hash
from uro_core.export import WorldBundle, chain_hashes, stamp_chain, verify_bundle


def _event(payload: dict) -> DomainEvent:
    return DomainEvent(
        event_id="e1", event_type="X", caused_by=CausedBy(kind="system"), payload=payload
    )


def test_the_hash_ignores_key_order_and_how_a_number_is_written() -> None:
    a = _event({"b": 1.0, "a": [{"y": 1e20, "x": "é"}], "f": 0.1, "t": True})
    b = _event({"t": True, "f": 0.1, "a": [{"x": "é", "y": 10**20}], "b": 1})
    assert canonical_event(a) == canonical_event(b)
    assert canonical_event(a) != canonical_event(_event({"b": 2, "a": [], "f": 0.1, "t": True}))
    assert compute_commit_hash(None, [a]) != compute_commit_hash(None, [a], version=1)


async def test_a_world_verifies_from_its_stored_events(store: PostgresEventStore) -> None:
    world = await store.create_world("verify me", tone=["grim"])
    await store.append_beat(
        world.main_branch_id,
        [
            sheet_updated(
                actor_id="a:x",
                sheet={"zeta": 1, "alpha": {"n": 2.0, "big": 1e20, "tiny": 1e-9}, "é": "ü\n"},
                ruleset_id="r",
            ),
            claim_recorded(claim_id="c:1", statement="It rained.", subject_refs=[]),
        ],
    )
    fork = await store.fork_branch(world.world_id, (await _head(store, world)), "other")
    await store.append_beat(
        fork.branch_id, [claim_recorded(claim_id="c:2", statement="Dry.", subject_refs=[])]
    )
    check = await store.verify_world(world.world_id)
    assert (check.verified, check.unverifiable, check.altered) == (3, 0, [])
    # a copy made from a bundle verifies too, under its own ids
    copy = await store.import_world(await store.export_world(world.world_id))
    assert (await store.verify_world(copy.world_id)).verified == 3


async def test_numbers_past_what_a_float_counts_exactly_verify(store: PostgresEventStore) -> None:
    world = await store.create_world("large")
    for n in (1e22, 1e23, 1.5e300, 1.7976931348623157e308, 123456789012345678.0, -0.0, 5e-324):
        await store.append_beat(
            world.main_branch_id, [sheet_updated(actor_id="a", sheet={"n": n}, ruleset_id="r")]
        )
    assert (await store.verify_world(world.world_id)).altered == []


async def _head(store: PostgresEventStore, world) -> str:  # type: ignore[no-untyped-def]
    branch = await store.get_branch(world.main_branch_id)
    assert branch is not None and branch.head_commit is not None
    return branch.head_commit


async def test_an_edited_event_is_named_and_an_older_commit_is_not_judged(
    store: PostgresEventStore,
) -> None:
    world = await store.create_world("edited")
    commit = await store.append_beat(
        world.main_branch_id,
        [claim_recorded(claim_id="c:1", statement="The door is shut.", subject_refs=[])],
    )
    async with store.pool.acquire() as conn:
        await conn.execute(
            "UPDATE events SET payload = jsonb_set(payload, '{statement}', '\"It is open.\"') "
            "WHERE commit_id = $1",
            commit.commit_id,
        )
    check = await store.verify_world(world.world_id)
    assert check.altered == [commit.commit_id] and check.verified == 1
    async with store.pool.acquire() as conn:
        await conn.execute(
            "UPDATE commits SET hash_version = 1 WHERE commit_id = $1", commit.commit_id
        )
    check = await store.verify_world(world.world_id)
    assert check.altered == [] and check.unverifiable == 1


async def test_a_bundle_from_before_still_imports(store: PostgresEventStore) -> None:
    world = await store.create_world("older")
    bundle = await store.export_world(world.world_id)
    from uro_core.export import _manifest_digest

    for commit_id, digest in chain_hashes(bundle.commits, version=1).items():
        next(c for c in bundle.commits if c.commit_id == commit_id).commit_hash = digest
    bundle.v = 1
    bundle.manifest_hash = _manifest_digest(bundle)
    older = WorldBundle.model_validate_json(bundle.model_dump_json())
    verify_bundle(older)
    assert (await store.import_world(older)).name == "older"
    stamp_chain(older)
    assert older.v == 2
