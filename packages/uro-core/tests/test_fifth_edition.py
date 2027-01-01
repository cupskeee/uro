"""The fifth edition plugin inside the engine: a world that plays by it, its fights turn by turn, a
fork, and time passing. The rules themselves are tested in `packages/uro-5e/tests`. (D-150)"""

from collections.abc import AsyncIterator
from typing import Any

import pytest
from uro_5e import character as ch
from uro_core.adapters.postgres.store import PostgresEventStore
from uro_core.characters import answer_character_choice, award_character, start_campaign
from uro_core.domain.events import (
    SceneTold,
    actor_created,
    beat_resolved,
    sheet_updated,
    thread_created,
)
from uro_core.domain.ids import new_id
from uro_core.pipeline.encounter import ChoiceRefused, TurnChoice
from uro_core.pipeline.engine import Engine
from uro_core.pipeline.plan import BeatPlan, PlanMechanic
from uro_core.providers.adapters.stub import hashing_embedding
from uro_core.providers.base import CompletionRequest
from uro_core.providers.router import ProviderRouter
from uro_core.rulesets import registry
from uro_core.rulesets.base import CharSpec, CharSpecError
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


async def _with_tobin(store: PostgresEventStore, spec: dict[str, Any]) -> tuple[Any, Any, str]:
    """A story with a hurt companion in it, just told as being there."""
    engine, campaign, _ = await _play(store, spec, {"monster": "ogre"})
    hurt = {**engine._ruleset.new_character(CharSpec(data={"monster": "guard"}), Rng(0))}
    hurt |= {"hps": [2], "hp": 2}
    await store.append_beat(
        campaign.branch_id,
        [
            actor_created(actor_id="a:tobin", name="Tobin"),
            sheet_updated(actor_id="a:tobin", sheet=hurt, ruleset_id="uro-5e"),
            beat_resolved(
                beat_id=new_id(),
                participant_id="p1",
                intent_text="I wait",
                narration="Tobin limps in.",
                scene=SceneTold(present=["a:tobin"]),
            ),
        ],
    )
    return engine, campaign, await store.campaign_pc(campaign.campaign_id)


async def test_a_spell_said_in_words_is_paid_for_and_reaches_a_friend(
    store: PostgresEventStore,
) -> None:
    engine, campaign, pc = await _with_tobin(
        store, {"class": "cleric", "level": 3, "spells": ["cure-wounds"]}
    )
    before = await store.get_sheet(campaign.branch_id, pc)
    plan = BeatPlan(
        mechanics=[PlanMechanic(affordance="use-power", context="Cure Wounds", target="Tobin")]
    )
    beat = await engine.run_beat(campaign, "p1", "I cast Cure Wounds on Tobin", plan=plan)
    assert beat.outcomes[0].outcome == "success" and "Tobin" in beat.check_traces[0]
    assert "a:tobin" not in beat.check_traces[0]
    after = await store.get_sheet(campaign.branch_id, pc)
    assert after["slots"]["1"] == before["slots"]["1"] - 1
    assert (await store.get_sheet(campaign.branch_id, "a:tobin"))["hp"] > 2
    await store.rebuild_projections(campaign.world_id)
    assert (await store.get_sheet(campaign.branch_id, "a:tobin"))["hp"] > 2


async def test_a_night_said_or_chosen_is_a_day_and_rests_everyone(
    store: PostgresEventStore,
) -> None:
    engine, campaign, _ = await _with_tobin(store, {"class": "wizard", "level": 3})
    branch = campaign.branch_id
    began = await store.current_world_time(branch)
    short = BeatPlan(mechanics=[PlanMechanic(affordance="rest", context="short")])
    await engine.run_beat(campaign, "p1", "We stop for an hour", plan=short)
    assert await store.current_world_time(branch) == began
    long = BeatPlan(mechanics=[PlanMechanic(affordance="rest", context="long")])
    # the player's own words pass a day too: it is the same night, not two
    beat = await engine.run_beat(campaign, "p1", "We sleep until morning", plan=long)
    assert beat.world_day == await store.current_world_time(branch) == began + 1
    assert (await store.get_sheet(branch, "a:tobin"))["hp"] == 11

    rested = {"rest": "long"}
    await answer_character_choice(store, campaign, "p1", "rest", rested, on_days=engine.rest)
    assert await store.current_world_time(branch) == began + 2
    await answer_character_choice(store, campaign, "p1", "rest", rested)
    assert await store.current_world_time(branch) == began + 3


async def test_an_answer_reaches_who_is_there_and_nobody_else(store: PostgresEventStore) -> None:
    _, campaign, _ = await _with_tobin(
        store, {"class": "cleric", "level": 3, "spells": ["cure-wounds"]}
    )
    cure = {"spell": "cure-wounds", "target": "a:tobin"}
    await answer_character_choice(store, campaign, "p1", "cast", cure)
    assert (await store.get_sheet(campaign.branch_id, "a:tobin"))["hp"] > 2
    for who in ("a:nobody", next(a.actor_id for a in await store.list_actors(campaign.branch_id)
                                 if a.name == "Ogre")):  # fmt: skip
        with pytest.raises(CharSpecError, match="aren't with you"):
            await answer_character_choice(store, campaign, "p1", "cast", {**cure, "target": who})


class _Giving(_Narrator):
    """A telling in which a potion is bought, as its reader reports it."""

    async def complete(self, req: CompletionRequest) -> str:
        return (
            '{"actors": [], "claims": [], "cues": [{"key": "paid", "text": "two gold pieces"},'
            ' {"key": "gained", "text": "a healing potion"}]}'
        )


async def test_what_the_story_gives_is_on_the_sheet_and_can_be_taken_back(
    store: PostgresEventStore,
) -> None:
    told, campaign, pc = await _with_tobin(store, {"class": "wizard", "level": 3})
    engine = Engine(store, ProviderRouter(bindings={}, default=_Giving()), ruleset=told._ruleset)
    before = await store.get_sheet(campaign.branch_id, pc)
    await engine.run_beat(campaign, "p1", "I buy a potion", plan=BeatPlan())
    after = await store.get_sheet(campaign.branch_id, pc)
    assert after["gold"] == before["gold"] - 2
    assert after["pack"]["potion-of-healing"] == before["pack"]["potion-of-healing"] + 1
    await store.rebuild_projections(campaign.world_id)
    assert await store.get_sheet(campaign.branch_id, pc) == after
    await answer_character_choice(store, campaign, "p1", "found", {"undo": True})
    back = await store.get_sheet(campaign.branch_id, pc)
    assert (back["gold"], back["pack"]) == (before["gold"], before["pack"])


async def test_a_night_and_a_gift_in_one_turn_both_stay(store: PostgresEventStore) -> None:
    told, campaign, pc = await _with_tobin(store, {"class": "wizard", "level": 3})
    sheet = await store.get_sheet(campaign.branch_id, pc)
    await store.append_beat(
        campaign.branch_id,
        [sheet_updated(actor_id=pc, sheet={**sheet, "hp": 1}, ruleset_id="uro-5e")],
    )
    engine = Engine(store, ProviderRouter(bindings={}, default=_Giving()), ruleset=told._ruleset)
    plan = BeatPlan(mechanics=[PlanMechanic(affordance="rest", context="long")])
    await engine.run_beat(campaign, "p1", "I sleep, and pay for the room", plan=plan)
    after = await store.get_sheet(campaign.branch_id, pc)
    assert after["hp"] == after["max_hp"] and after["gold"] == sheet["gold"] - 2


async def test_a_plot_the_story_finishes_is_worth_a_fight(store: PostgresEventStore) -> None:
    told, campaign, pc = await _with_tobin(store, {"class": "wizard", "level": 3})
    plot = f"t:{new_id()}"
    await store.append_beat(
        campaign.branch_id,
        [
            thread_created(
                thread_id=plot,
                stakes="Who robbed the mill?",
                state="active",
                provenance="emergent",
            )
        ],
    )

    class _Solved(_Narrator):
        async def complete(self, req: CompletionRequest) -> str:
            return f'{{"actors": [], "claims": [], "resolves": ["{plot}"]}}'

    engine = Engine(store, ProviderRouter(bindings={}, default=_Solved()), ruleset=told._ruleset)
    beat = await engine.run_beat(campaign, "p1", "I name who robbed the mill", plan=BeatPlan())
    assert [(t.thread_id, t.to_state) for t in beat.threads_changed] == [(plot, "resolved")]
    after = await store.get_sheet(campaign.branch_id, pc)
    assert after["wins"] == 1 and after["plots"] == [plot]
    view = await award_character(store, campaign, "p1", {"levels": 1})
    assert view.sheet and view.sheet["levels_ready"] == 1
    assert "level" in {c.id for c in view.choices}


# --- what the review found (2027-01-01) ---


async def test_help_for_someone_out_of_reach_is_not_done_to_oneself(
    store: PostgresEventStore,
) -> None:
    engine, campaign, pc = await _with_tobin(
        store, {"class": "cleric", "level": 3, "spells": ["cure-wounds"]}
    )
    branch = campaign.branch_id
    sheet = {**(await store.get_sheet(branch, pc)), "hp": 2}
    hurt = sheet_updated(actor_id=pc, sheet=sheet, ruleset_id="uro-5e")
    away = beat_resolved(
        beat_id=new_id(),
        participant_id="p1",
        intent_text="I wait",
        narration="Tobin has gone for help; the Ogre is said to be near.",
        scene=SceneTold(present=[]),
        pc_actor_id=pc,
    )
    await store.append_beat(branch, [hurt, away])

    async def use(context: str, target: str, *allies: str) -> Any:
        power = PlanMechanic(
            affordance="use-power", context=context, target=target, allies=list(allies)
        )
        words = f"{context}, for {target}"
        beat = await engine.run_beat(campaign, "p1", words, plan=BeatPlan(mechanics=[power]))
        return beat.outcomes[0].outcome, await store.get_sheet(branch, pc)

    for who in ("a:tobin", "Nobody Here"):
        for what in ("Cure Wounds", "healing potion"):
            assert await use(what, who) == ("failure", sheet), (what, who)
    # for themself, however the plan says it, and before a friend beside them
    outcome, after = await use("healing potion", "me", "a:tobin")
    assert outcome == "success" and after["hp"] > 2
    outcome, later = await use("Cure Wounds", pc)
    assert outcome == "success" and later["hp"] > after["hp"]


async def test_a_night_before_a_fight_is_still_a_night(store: PostgresEventStore) -> None:
    engine, campaign, _ = await _with_tobin(store, {"class": "wizard", "level": 5})
    branch = campaign.branch_id
    ogre = next(a.actor_id for a in await store.list_actors(branch) if a.name == "Ogre")
    began = await store.current_world_time(branch)
    plan = BeatPlan(
        mechanics=[PlanMechanic(affordance="rest", context="long"), *_attack(ogre).mechanics]
    )
    beat = await engine.run_beat(campaign, "p1", "I rest, then attack the ogre", plan=plan)
    assert beat.encounter is not None
    assert await store.current_world_time(branch) == began + 1 == beat.world_day
    assert (await store.get_sheet(branch, "a:tobin"))["hp"] == 11  # the friend slept too
    assert await engine.fight_status(campaign) is not None


@pytest.mark.parametrize("bad", [True, ["x"], {"s": {1, 2}}])
async def test_a_hook_that_answers_nonsense_loses_no_turn(
    store: PostgresEventStore, monkeypatch: pytest.MonkeyPatch, bad: Any
) -> None:
    engine, campaign, pc = await _with_tobin(store, {"class": "wizard", "level": 3})
    before = await store.get_sheet(campaign.branch_id, pc)
    monkeypatch.setattr(engine._ruleset, "on_cues", lambda sheet, cues: bad, raising=False)
    beat = await engine.run_beat(campaign, "p1", "I wait", plan=BeatPlan())
    assert beat.commit_id and await store.get_sheet(campaign.branch_id, pc) == before


async def test_an_award_nobody_can_read_is_refused(store: PostgresEventStore) -> None:
    _, campaign, _ = await _with_tobin(store, {"class": "wizard", "level": 3})
    for award in ({"xp": float("inf")}, {"level": 1}):
        with pytest.raises(CharSpecError):
            await award_character(store, campaign, "p1", award)


async def test_target_is_an_older_rulesets_own_word(
    store: PostgresEventStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    from uro_core.rulesets.base import Choice
    from uro_core.rulesets.uro_basic import UroBasic

    class Older(UroBasic):
        def pending_choices(self, sheet: dict[str, Any]) -> list[Choice]:
            return [Choice(id="boost", prompt="Which?")]

        def answer_choice(
            self, sheet: dict[str, Any], choice_id: str, answer: dict[str, Any]
        ) -> dict[str, Any]:
            return {**sheet, "boosted": answer["target"]}

        def progression(self, sheet: dict[str, Any], award: Any) -> dict[str, Any]:
            return {**sheet, "n": int(award.data["xp"])}

    async def older(*_: Any) -> Older:
        return Older()

    world = await store.create_world(f"Older-{new_id()}", ruleset_id="uro-basic")
    campaign = await start_campaign(
        store, world.world_id, world.main_branch_id, participant_id="p1", new_pc_name="Ada"
    )
    monkeypatch.setattr("uro_core.characters.resolve_for_campaign", older)
    await answer_character_choice(store, campaign, "p1", "boost", {"target": "strength"})
    pc = await store.campaign_pc(campaign.campaign_id)
    assert (await store.get_sheet(campaign.branch_id, pc))["boosted"] == "strength"
    # a ruleset that trusts the number it is given: refused, not a server error
    with pytest.raises(CharSpecError):
        await award_character(store, campaign, "p1", {"xp": float("inf")})
