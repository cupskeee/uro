"""Two writers on one branch: neither silently erases the other (D-139)."""

import asyncio
from collections.abc import AsyncIterator, Awaitable, Callable

import pytest
from uro_core.adapters.postgres.store import PostgresEventStore
from uro_core.characters import ChoiceError, answer_character_choice
from uro_core.domain.events import (
    CausedBy,
    DomainEvent,
    actor_created,
    claim_recorded,
    counter_changed,
    encounter_started,
    sheet_updated,
)
from uro_core.domain.ids import new_id
from uro_core.engines.rules import FiredAction, evaluate_rules
from uro_core.errors import StaleStateError
from uro_core.pipeline.engine import Engine
from uro_core.pipeline.plan import BeatPlan, PlanMechanic
from uro_core.providers.adapters.stub import StubProvider
from uro_core.providers.base import CompletionRequest
from uro_core.providers.router import ProviderRouter
from uro_core.rulesets.base import CharSpec
from uro_core.rulesets.rng import Rng
from uro_core.rulesets.uro_pbta import UroPbtA
from uro_core.timeline.models import Campaign
from uro_core.worldpack.rules import RulePack

PLAN = BeatPlan(mechanics=[PlanMechanic(affordance="read_the_situation")])


class _Interrupted(StubProvider):
    """Narrates, but first lets another writer in."""

    def __init__(self, meanwhile: Callable[[], Awaitable[object]]) -> None:
        super().__init__()
        self._meanwhile = meanwhile

    async def stream(self, request: CompletionRequest) -> AsyncIterator[str]:
        await self._meanwhile()
        yield "It happens."


async def _campaign(store: PostgresEventStore, seed: int) -> Campaign:
    rs = UroPbtA()
    w = await store.create_world(f"two writers {new_id()}")
    return await store.start_campaign(
        w.world_id,
        w.main_branch_id,
        participant_id="p1",
        new_pc_name="Ada",
        new_pc_id="a:ada",
        pc_sheet=rs.new_character(CharSpec(), Rng(0)),
        ruleset_id=rs.id,
        seed=seed,
    )


async def _seed_that_writes_the_sheet(store: PostgresEventStore) -> int:
    """A seed whose first check changes the sheet (a miss gives XP)."""
    for seed in range(1, 60):
        c = await _campaign(store, seed)
        engine = Engine(
            store, ProviderRouter(bindings={}, default=StubProvider()), ruleset=UroPbtA()
        )
        before = await store.get_sheet(c.branch_id, "a:ada")
        await engine.run_beat(c, "p1", "I size it up.", plan=PLAN)
        if await store.get_sheet(c.branch_id, "a:ada") != before:
            return seed
    raise AssertionError("no seed misses")


async def test_a_sheet_changed_while_the_turn_is_told_is_not_erased(
    store: PostgresEventStore,
) -> None:
    c = await _campaign(store, await _seed_that_writes_the_sheet(store))
    before = await store.get_sheet(c.branch_id, "a:ada")
    assert before is not None
    changed = {**before, "marker": "written meanwhile"}

    async def other() -> None:
        await store.append_beat(
            c.branch_id, [sheet_updated(actor_id="a:ada", sheet=changed, ruleset_id="uro-pbta")]
        )

    engine = Engine(
        store, ProviderRouter(bindings={}, default=_Interrupted(other)), ruleset=UroPbtA()
    )
    with pytest.raises(StaleStateError):
        await engine.run_beat(c, "p1", "I size it up.", plan=PLAN)
    assert await store.get_sheet(c.branch_id, "a:ada") == changed
    assert await store.recent_beats(c.branch_id, 5) == []  # nothing of the turn was saved


async def test_a_change_the_turn_doesnt_write_over_lets_it_commit(
    store: PostgresEventStore,
) -> None:
    c = await _campaign(store, await _seed_that_writes_the_sheet(store))

    async def other() -> None:
        await store.append_beat(
            c.branch_id, [claim_recorded(claim_id="c:x", statement="It rains.", subject_refs=[])]
        )

    engine = Engine(
        store, ProviderRouter(bindings={}, default=_Interrupted(other)), ruleset=UroPbtA()
    )
    await engine.run_beat(c, "p1", "I size it up.", plan=PLAN)
    assert len(await store.recent_beats(c.branch_id, 5)) == 1


async def test_concurrent_appends_make_one_line_of_commits(store: PostgresEventStore) -> None:
    # the branch's row lock: without it two appends take the same parent and one is lost
    w = await store.create_world(f"line {new_id()}")

    async def write(n: int) -> None:
        await store.append_beat(
            w.main_branch_id,
            [claim_recorded(claim_id=f"c:{n}", statement=f"Fact {n}.", subject_refs=[])],
        )

    await asyncio.gather(*(write(n) for n in range(12)))
    entries = await store.lineage(w.main_branch_id, 50)
    assert [e.depth for e in entries] == list(range(12, -1, -1))
    assert len(await store.list_claims(w.main_branch_id)) == 12


def _gold(n: int) -> DomainEvent:
    return counter_changed(
        scope_ref="f:a", key="gold", to_value=n, caused_by=CausedBy(kind="module", rule_id="r")
    )


async def test_a_rule_counts_again_when_another_writer_gets_in_first(
    store: PostgresEventStore,
) -> None:
    w = await store.create_world(f"count {new_id()}")
    branch = w.main_branch_id
    await store.append_beat(branch, [_gold(1)])
    engine = Engine(store, ProviderRouter(bindings={}, default=StubProvider()))
    read = store.get_counter
    raced = False

    async def slow_read(*args: str) -> int | None:
        nonlocal raced
        value = await read(*args)
        if not raced:  # another process counts between this rule's read and its write
            raced = True
            await store.append_beat(branch, [_gold(5)])
        return value

    pack = RulePack(
        rules_api_version=8,
        rules=[
            {
                "id": "r",
                "trigger": {"event": "ActorCreated"},
                "scope": {"faction": "f:a"},
                "then": [{"do": "adjust_counter", "scope_ref": "f:a", "key": "gold", "delta": 1}],
            }
        ],
    )
    trigger = [actor_created(actor_id="a:z", name="Z")]
    commit = await store.append_beat(branch, trigger)
    store.get_counter = slow_read  # type: ignore[method-assign]

    async def fire() -> list[FiredAction]:
        return await evaluate_rules(
            store, branch, rules=pack.rules, trigger_events=trigger, world_day=0
        )

    await engine._consequences(branch, fire, commit.commit_id, "test")
    assert raced and await read(branch, "f:a", "gold") == 6


async def test_an_append_at_a_head_that_moved_is_refused(store: PostgresEventStore) -> None:
    w = await store.create_world(f"head {new_id()}")
    branch = await store.get_branch(w.main_branch_id)
    assert branch is not None
    event = _gold(1)
    await store.append_beat(w.main_branch_id, [event], expected_head=branch.head_commit)
    with pytest.raises(StaleStateError):
        await store.append_beat(w.main_branch_id, [event], expected_head=branch.head_commit)


async def test_an_empty_commit_is_refused(store: PostgresEventStore) -> None:
    w = await store.create_world(f"empty {new_id()}")
    with pytest.raises(ValueError, match="at least one event"):
        await store.append_beat(w.main_branch_id, [])


async def test_two_who_adopt_one_character_at_once_dont_share_it(
    store: PostgresEventStore,
) -> None:
    c = await _campaign(store, 1)
    await store.append_beat(c.branch_id, [actor_created(actor_id="a:bo", name="Bo")])
    got = await asyncio.gather(
        *(
            store.bind_pc(c.campaign_id, participant_id=p, adopt_actor_id="a:bo")
            for p in ("p2", "p3", "p4")
        ),
        return_exceptions=True,
    )
    assert sum(g == "a:bo" for g in got) == 1
    assert sum(isinstance(g, ValueError) for g in got) == 2


async def test_a_choice_waits_for_the_fight_to_end(store: PostgresEventStore) -> None:
    c = await _campaign(store, 1)
    sheet = await store.get_sheet(c.branch_id, "a:ada")
    fighters = [{"actor_id": "a:ada", "team": "x", "sheet": sheet, "is_pc": True}]
    await store.append_beat(
        c.branch_id,
        [
            encounter_started(
                encounter_id="e:1",
                participants=["a:ada"],
                interactive=True,
                seed=1,
                combatants=fighters,
                ruleset_id="uro-pbta",
            )
        ],
    )
    with pytest.raises(ChoiceError, match="in a fight"):
        await answer_character_choice(store, c, "p1", "anything", {})
