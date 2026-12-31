"""D-98: a streamed beat hands its caller what the engine knows about it — the ruleset's check
results, suggestions, the beat's mode, the in-fiction day after it, and the entities it made —
which `beat_committed`, `uro play` and `uro connect` show beside the narration."""

import asyncio
import json
from collections.abc import AsyncIterator
from typing import Any

import pytest
from uro_cli.main import beat_detail_lines
from uro_core.adapters.postgres.store import PostgresEventStore
from uro_core.domain.ids import new_id
from uro_core.pipeline.engine import BeatMechanics, BeatResult, Engine, rules_first
from uro_core.providers.adapters.stub import StubProvider
from uro_core.providers.base import CompletionRequest
from uro_core.providers.router import ProviderRouter


class _Naming(StubProvider):
    """The stub's narration; an extractor that names one new person and one new place."""

    async def complete(self, req: CompletionRequest) -> str:
        if req.stage_tag != "extractor":
            return await super().complete(req)
        return json.dumps(
            {
                "actors": [{"name": "Jun Abe", "role": "pilot"}],
                "places": [{"name": "The Dive Lock", "description": "Where divers lock out."}],
                "claims": [],
            }
        )


async def test_the_stream_hands_back_the_beat(store: PostgresEventStore) -> None:
    world = await store.create_world(f"details-{new_id()}")
    campaign = await store.start_campaign(
        world.world_id, world.main_branch_id, participant_id="p1", new_pc_name="Sam"
    )
    engine = Engine(store, ProviderRouter(bindings={}, default=_Naming()))
    got: list[BeatResult] = []
    async for _ in engine.run_beat_stream(
        campaign, "p1", "I sleep until morning.", on_result=got.append
    ):
        pass
    (result,) = got
    assert result.mode == "freeroam" and result.world_day == 1  # the day the intent passed
    assert {(c.kind, c.name) for c in result.created} >= {
        ("actor", "Jun Abe"),
        ("place", "The Dive Lock"),
    }
    head = (await store.get_branch(campaign.branch_id)).head_commit  # type: ignore[union-attr]
    assert result.commit_id != "" and head is not None


def test_the_cli_shows_the_details() -> None:
    lines = beat_detail_lines(
        {
            "checks": [{"actor_id": "a:sam", "affordance": "persuade", "outcome": "success"}],
            "mode": "encounter",
            "world_day": 4,
            "created": [{"kind": "actor", "id": "a:abe", "name": "Jun Abe"}],
            "suggestions": ["ask about the dive", "check the lock"],
        },
        previous_day=3,
    )
    assert lines == [
        "  · persuade: success",
        "  · a fight was resolved",
        "  · day 4",
        "  + new: Jun Abe (actor)",
        "  ? you could: ask about the dive; check the lock",
    ]
    assert beat_detail_lines({"world_day": 4}, previous_day=4) == []  # nothing new, no lines
    assert beat_detail_lines({"world_day": 4}, previous_day=None) == ["  · day 4"]  # first seen
    others = beat_detail_lines({"suggestions": ["hide"]}, previous_day=None, mine=False)
    assert others == []  # another player's suggestions aren't offered to you


async def test_the_servers_beat_runner_yields_the_result_last(store: PostgresEventStore) -> None:
    # the real engine_deps wiring (not a fake run_beat): narration, then the BeatResult
    from uro_server.app import engine_deps

    world = await store.create_world(f"runner-{new_id()}")
    campaign = await store.start_campaign(
        world.world_id, world.main_branch_id, participant_id="p1", new_pc_name="Sam"
    )
    engine = Engine(store, ProviderRouter(bindings={}, default=_Naming()))
    deps = engine_deps(store, engine, {"tok": "p1"})
    items = [x async for x in deps.run_beat(campaign.campaign_id, "p1", "I look around.")]
    assert isinstance(items[-1], BeatResult)
    assert all(isinstance(x, str) for x in items[:-1])
    assert {c.name for c in items[-1].created} >= {"Jun Abe", "The Dive Lock"}


async def test_the_rules_answer_comes_before_the_story(store: PostgresEventStore) -> None:
    # D-100: a check resolves before the narrator speaks; a streaming caller hears it first
    from uro_core.pipeline.plan import BeatPlan, PlanMechanic
    from uro_core.rulesets.base import CharSpec
    from uro_core.rulesets.rng import Rng
    from uro_core.rulesets.uro_basic import UroBasic

    rs = UroBasic()
    world = await store.create_world(f"rules-first-{new_id()}")
    campaign = await store.start_campaign(
        world.world_id,
        world.main_branch_id,
        participant_id="p1",
        new_pc_name="Ada",
        new_pc_id=f"a:ada-{new_id()}",
        pc_sheet=rs.new_character(CharSpec(data={"abilities": {"CHA": 14}}), Rng(0)),
        ruleset_id="uro-basic",
        seed=7,
    )
    engine = Engine(store, ProviderRouter(bindings={}, default=_Naming()), ruleset=rs)
    plan = BeatPlan(
        triggers=["change_disposition"], mechanics=[PlanMechanic(affordance="persuade")]
    )
    order: list[object] = []
    async for chunk in engine.run_beat_stream(
        campaign, "p1", "I talk the guard down.", plan=plan, on_mechanics=order.append
    ):
        order.append(chunk)
    first = order[0]
    assert isinstance(first, BeatMechanics) and first.mode == "freeroam"
    assert [(c.affordance, bool(c.outcome)) for c in first.outcomes] == [("persuade", True)]
    assert all(isinstance(x, str) for x in order[1:])  # then the narration
    plain: list[object] = []
    async for _ in engine.run_beat_stream(campaign, "p1", "I wait.", on_mechanics=plain.append):
        pass
    assert plain == []  # no check, no fight: nothing to tell first


class _SlowToStart(StubProvider):
    """A narrator that has said nothing until it is let go."""

    def __init__(self) -> None:
        super().__init__()
        self.asked, self.go = asyncio.Event(), asyncio.Event()

    async def stream(self, req: CompletionRequest) -> AsyncIterator[str]:
        self.asked.set()
        await self.go.wait()
        async for chunk in super().stream(req):
            yield chunk


async def _a_check(store: PostgresEventStore, narrator: StubProvider) -> tuple[Any, Any]:
    from uro_core.pipeline.plan import BeatPlan, PlanMechanic
    from uro_core.rulesets.base import CharSpec
    from uro_core.rulesets.rng import Rng
    from uro_core.rulesets.uro_basic import UroBasic

    world = await store.create_world(f"roll-first-{new_id()}")
    campaign = await store.start_campaign(
        world.world_id,
        world.main_branch_id,
        participant_id="p1",
        new_pc_name="Ada",
        pc_sheet=UroBasic().new_character(CharSpec(), Rng(0)),
        ruleset_id="uro-basic",
        seed=7,
    )
    engine = Engine(store, ProviderRouter(bindings={}, default=narrator), ruleset=UroBasic())
    plan = BeatPlan(
        triggers=["change_disposition"], mechanics=[PlanMechanic(affordance="persuade")]
    )
    return campaign, lambda told: engine.run_beat_stream(
        campaign, "p1", "I talk the guard down.", plan=plan, on_mechanics=told
    )


async def test_the_roll_is_handed_on_while_the_narrator_is_still_silent(
    store: PostgresEventStore,
) -> None:
    # D-148: it used to wait for the first words, though the rules had decided long before
    narrator = _SlowToStart()
    _, beat = await _a_check(store, narrator)
    stream = rules_first(beat)
    first = await asyncio.wait_for(anext(stream), 10)
    assert isinstance(first, BeatMechanics) and first.outcomes[0].affordance == "persuade"
    assert not narrator.go.is_set()
    narrator.go.set()
    rest = [chunk async for chunk in stream]
    assert rest and all(isinstance(chunk, str) for chunk in rest)


async def test_stopping_after_the_roll_saves_nothing(store: PostgresEventStore) -> None:
    narrator = _SlowToStart()
    campaign, beat = await _a_check(store, narrator)
    before = (await store.get_branch(campaign.branch_id)).head_commit  # type: ignore[union-attr]
    stream = rules_first(beat)
    assert isinstance(await asyncio.wait_for(anext(stream), 10), BeatMechanics)
    await stream.aclose()  # type: ignore[attr-defined]
    narrator.go.set()
    await asyncio.sleep(0)
    after = (await store.get_branch(campaign.branch_id)).head_commit  # type: ignore[union-attr]
    assert after == before


async def test_rules_first_passes_on_a_plain_a_failed_and_an_empty_beat() -> None:
    mechanics = BeatMechanics(mode="freeroam", outcomes=[])

    async def plain(told: Any) -> AsyncIterator[str]:
        yield "a"
        yield "b"

    async def at_once(told: Any) -> AsyncIterator[str]:
        told(mechanics)
        yield "a"

    async def failed(told: Any) -> AsyncIterator[str]:
        told(mechanics)
        raise ValueError("the narrator is away")
        yield ""

    async def empty(told: Any) -> AsyncIterator[str]:
        return
        yield ""

    assert [c async for c in rules_first(plain)] == ["a", "b"]
    assert [c async for c in rules_first(at_once)] == [mechanics, "a"]
    assert [c async for c in rules_first(empty)] == []
    got: list[Any] = []
    with pytest.raises(ValueError, match="away"):
        async for chunk in rules_first(failed):
            got.append(chunk)
    assert got == [mechanics]
