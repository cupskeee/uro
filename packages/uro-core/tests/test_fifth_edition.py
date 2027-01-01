"""The fifth edition plugin inside the engine: a world that plays by it, its fights turn by turn, a
fork, and time passing. The rules themselves are tested in `packages/uro-5e/tests`. (D-150)"""

from collections.abc import AsyncIterator
from typing import Any

import pytest
from uro_5e import character as ch
from uro_core.adapters.postgres.store import PostgresEventStore
from uro_core.characters import start_campaign
from uro_core.domain.events import actor_created, sheet_updated
from uro_core.domain.ids import new_id
from uro_core.pipeline.encounter import ChoiceRefused, TurnChoice
from uro_core.pipeline.engine import Engine
from uro_core.pipeline.plan import BeatPlan, PlanMechanic
from uro_core.providers.adapters.stub import hashing_embedding
from uro_core.providers.base import CompletionRequest
from uro_core.providers.router import ProviderRouter
from uro_core.rulesets import registry
from uro_core.rulesets.base import CharSpec
from uro_core.rulesets.rng import Rng


class _Narrator:
    async def stream(self, req: CompletionRequest) -> AsyncIterator[str]:
        yield "Steel rings."

    async def complete(self, req: CompletionRequest) -> str:
        return '{"actors": [], "claims": []}'

    async def embed(self, texts: list[str]) -> list[list[float]]:
        return [hashing_embedding(t) for t in texts]


def _attack(foe: str) -> BeatPlan:
    return BeatPlan(
        triggers=["violence"], mechanics=[PlanMechanic(affordance="attack", target=foe)]
    )


async def _play(store: PostgresEventStore, spec: dict[str, Any], foe: dict[str, Any]) -> Any:
    world = await store.create_world(f"Fifth-{new_id()}", ruleset_id="uro-5e")
    campaign = await start_campaign(
        store,
        world.world_id,
        world.main_branch_id,
        participant_id="p1",
        new_pc_name="Ada",
        spec=spec,
        seed=7,
        encounters="turns",
    )
    ruleset = await registry.resolve_for_campaign(store, campaign)
    sheet, foe_id = ruleset.new_character(CharSpec(data=foe), Rng(1)), f"a:foe-{new_id()}"
    await store.append_beat(
        campaign.branch_id,
        [
            actor_created(actor_id=foe_id, name="Ogre"),
            sheet_updated(actor_id=foe_id, sheet=sheet, ruleset_id="uro-5e"),
        ],
    )
    engine = Engine(store, ProviderRouter(bindings={}, default=_Narrator()), ruleset=ruleset)
    return engine, campaign, _attack(foe_id)


async def test_a_story_by_fifth_edition_rules(store: PostgresEventStore) -> None:
    engine, campaign, attack = await _play(
        store, {"class": "wizard", "level": 7}, {"monster": "ogre", "count": 2}
    )
    pc = await store.campaign_pc(campaign.campaign_id)
    look = BeatPlan(mechanics=[PlanMechanic(affordance="perception")])
    seen = await engine.run_beat(campaign, "p1", "I look around", plan=look)
    assert seen.checks == 1

    beat = await engine.run_beat(campaign, "p1", "I attack the ogre", plan=attack)
    assert beat.encounter is not None and beat.encounter.actor_id == pc
    assert beat.encounter.view and beat.encounter.view["kind"] == "grid"
    slots = (await store.get_sheet(campaign.branch_id, pc))["slots"]

    # one step the rules don't allow refuses the whole turn, and nothing is saved
    before = await engine.fight_status(campaign)
    wand = [{"kind": "cast:fireball"}, {"kind": "item:wand-of-fireballs"}]
    with pytest.raises(ChoiceRefused, match=r"step 2 \(item:wand-of-fireballs\): you have no"):
        await engine.run_beat(
            campaign, "p1", "x", action=TurnChoice(kind="turn", data={"steps": wand})
        )
    assert await engine.fight_status(campaign) == before

    for _ in range(30):
        if beat.encounter is None:
            break
        foe = next(a.targets[0] for a in beat.encounter.legal_actions if a.targets)
        kinds = {a.kind for a in beat.encounter.legal_actions}
        act = "cast:fireball" if "cast:fireball" in kinds else "cast:fire-bolt"
        steps = [{"kind": act if act in kinds else "attack", "target_id": foe}, {"kind": "end"}]
        beat = await engine.run_beat(
            campaign, "p1", "I burn them", action=TurnChoice(kind="turn", data={"steps": steps})
        )
    assert beat.encounter is None and await engine.fight_status(campaign) is None
    after = await store.get_sheet(campaign.branch_id, pc)
    assert after["slots"]["3"] < slots["3"]  # what the fight spent is on the sheet
    assert not after["dead"] and after["xp"] > ch.XP[6]  # two ogres beaten, and paid for


async def test_a_fork_mid_fight_rolls_the_same(store: PostgresEventStore) -> None:
    engine, campaign, attack = await _play(
        store, {"class": "fighter", "level": 9}, {"monster": "hill-giant", "count": 2}
    )
    opened = await engine.run_beat(campaign, "p1", "I attack the ogre", plan=attack)
    assert opened.encounter is not None
    head = (await store.get_branch(campaign.branch_id)).head_commit  # type: ignore[union-attr]
    fork = await store.fork_branch(campaign.world_id, head, f"mid-{new_id()}")
    other = await start_campaign(
        store,
        campaign.world_id,
        fork.branch_id,
        participant_id="p1",
        adopt_actor_id=opened.encounter.actor_id,
        encounters="turns",
    )
    foe = next(a.targets[0] for a in opened.encounter.legal_actions if a.kind == "attack")
    choice = TurnChoice(kind="attack", target_id=foe, data={"end": True})
    here = await engine.run_beat(campaign, "p1", "go", action=choice)
    there = await engine.run_beat(other, "p1", "go", action=choice)
    assert here.encounter == there.encounter


async def test_every_event_of_a_fight_rebuilds_the_same_sheets(store: PostgresEventStore) -> None:
    engine, campaign, attack = await _play(
        store, {"class": "barbarian", "level": 5}, {"monster": "goblin-warrior", "count": 3}
    )
    pc = await store.campaign_pc(campaign.campaign_id)
    beat = await engine.run_beat(campaign, "p1", "I attack the ogre", plan=attack)
    for _ in range(40):
        if beat.encounter is None:
            break
        beat = await engine.run_beat(
            campaign, "p1", "on", action=TurnChoice(kind="turn", data={"auto": True})
        )
    assert beat.encounter is None
    live = await store.get_sheet(campaign.branch_id, pc)
    await store.rebuild_projections(campaign.world_id)
    assert await store.get_sheet(campaign.branch_id, pc) == live
