"""Whatever happens to a world, its live rows are what its events say: the same as a fork at its
head, the state read at that commit, and a rebuild from the first event. Random histories, long
enough to cross snapshots."""

import json
import random

import pytest
from uro_core.adapters.postgres.projector import _SNAPSHOT_TABLES
from uro_core.adapters.postgres.store import PostgresEventStore
from uro_core.domain import events as E
from uro_core.domain.events import CausedBy, DomainEvent
from uro_core.domain.ids import new_id

SECTIONS = list(_SNAPSHOT_TABLES)
RULE = CausedBy(kind="module", rule_id="r")


def _some_event(rnd: random.Random) -> DomainEvent:
    a, b = (f"a:{rnd.randrange(6)}" for _ in range(2))
    p, c, i, t, f = (f"{k}:{rnd.randrange(4)}" for k in "pcitf")
    n = rnd.randrange(9)
    truth = rnd.choice(["true", "false", "unknown"])
    make = [
        lambda: E.actor_created(actor_id=a, name=f"N{n}", tier=n % 4, aliases=["x"][: n % 2]),
        lambda: E.actor_renamed(actor_id=a, name=f"R{n}"),
        lambda: E.actor_threat_noted(actor_id=a, threat=rnd.choice(["minor", "deadly"])),
        lambda: E.entity_alias_added(entity_id=a, alias=rnd.choice(["x", "y"])),
        lambda: E.claim_recorded(claim_id=c, statement=f"s{n}", subject_refs=[a], truth=truth),
        lambda: E.claim_truth_changed(claim_id=c, truth=truth, cause="c"),
        lambda: E.belief_changed(actor_id=a, claim_id=c, confidence=n / 10, learned_from=b),
        lambda: E.place_created(place_id=p, name=f"P{n}", description="d"[: n % 2]),
        lambda: E.place_state_changed(place_id=p, changes={"description": f"d{n}"}),
        lambda: E.place_destroyed(place_id=p),
        lambda: E.pc_bound(actor_id=a, participant_id=f"u{n % 2}", campaign_id="k1"),
        lambda: E.pc_released(actor_id=a, participant_id="u1", campaign_id="k1"),
        lambda: E.sheet_updated(actor_id=a, sheet={"hp": n, "n": [n]}, ruleset_id="r"),
        lambda: E.actor_died(actor_id=a, cause="x"),
        lambda: E.item_created(item_id=i, name="thing", owner_ref=a, data={"tags": ["w"]}),
        lambda: E.item_transferred(item_id=i, from_ref=rnd.choice(["", a]), to_ref=b),
        lambda: E.faction_created(faction_id=f, name=f"F{n}"),
        lambda: E.edge_added(src=a, rel_type="knows", dst=b, weight=n / 10),
        lambda: E.edge_removed(src=a, rel_type="knows", dst=b),
        lambda: E.thread_created(thread_id=t, stakes=f"st{n}", state="offered"),
        lambda: E.thread_state_changed(
            thread_id=t, to_state=rnd.choice(["offered", "active", "resolved"])
        ),
        lambda: E.counter_changed(scope_ref=a, key="k", to_value=n, caused_by=RULE),
        lambda: E.beat_resolved(
            beat_id=new_id(), participant_id="u1", intent_text="i", narration="n", threads=[t]
        ),
    ]
    return rnd.choice(make)()


@pytest.mark.parametrize("seed", [1, 2])
async def test_live_rows_are_what_the_events_say(store: PostgresEventStore, seed: int) -> None:
    rnd = random.Random(seed)
    world = await store.create_world(f"replay {new_id()}")
    branch = world.main_branch_id
    for _ in range(115):  # snapshots at 50 and 100, then a tail to replay
        await store.append_beat(branch, [_some_event(rnd) for _ in range(rnd.randrange(1, 6))])

    def rows(state: dict[str, object]) -> dict[str, str]:
        return {s: json.dumps(state[s], sort_keys=True, default=str) for s in SECTIONS}

    async def live(branch_id: str) -> dict[str, str]:
        return rows((await store.query_across([branch_id], SECTIONS))[branch_id])

    now = await live(branch)
    assert all(now[s] != "[]" for s in ("actors", "counters", "threads", "items"))
    head = (await store.get_branch(branch)).head_commit  # type: ignore[union-attr]
    assert head is not None
    fork = await store.fork_branch(world.world_id, head, "copy")
    assert await live(fork.branch_id) == now
    assert rows((await store.state_at(world.world_id, head, SECTIONS))[1]) == now
    await store.rebuild_projections(world.world_id)
    assert await live(branch) == now


async def test_a_thing_moves_only_from_who_has_it(store: PostgresEventStore) -> None:
    branch = (await store.create_world(f"item {new_id()}")).main_branch_id
    await store.append_beat(branch, [E.item_created(item_id="i:1", name="Key", owner_ref="a:1")])
    await store.append_beat(
        branch, [E.item_transferred(item_id="i:1", from_ref="a:2", to_ref="a:3")]
    )
    assert (await store.get_item(branch, "i:1"))["owner_ref"] == "a:1"  # type: ignore[index]
    await store.append_beat(
        branch, [E.item_transferred(item_id="i:1", from_ref="a:1", to_ref="a:3")]
    )
    assert (await store.get_item(branch, "i:1"))["owner_ref"] == "a:3"  # type: ignore[index]


async def test_a_plot_on_offer_ages_like_one_under_way(store: PostgresEventStore) -> None:
    branch = (await store.create_world(f"age {new_id()}")).main_branch_id
    states = ("offered", "active", "dormant", "resolved")
    await store.append_beat(
        branch, [E.thread_created(thread_id=f"t:{s}", stakes=s, state=s) for s in states]
    )
    await store.append_beat(
        branch,
        [E.beat_resolved(beat_id="b", participant_id="u", intent_text="i", narration="n")],
    )
    rows = (await store.query_across([branch], ["threads"]))[branch]["threads"]
    assert {r["thread_id"]: r["beats_live"] for r in rows} == {
        "t:offered": 1,
        "t:active": 1,
        "t:dormant": 0,
        "t:resolved": 0,
    }
