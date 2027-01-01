"""What a ruleset may refuse, whichever ruleset it is: an action its rules don't allow as asked
(D-149), and a build a player may not have though an author may (D-151)."""

from typing import Any

import pytest
from uro_core.adapters.postgres.store import PostgresEventStore
from uro_core.characters import preview_character, start_campaign
from uro_core.pipeline.encounter import ChoiceRefused, TurnChoice, open_fight, take_turn
from uro_core.rulesets import registry
from uro_core.rulesets.base import ActionRefused, CharSpec, CharSpecError, Combatant, SpecProblem
from uro_core.rulesets.rng import Rng
from uro_core.rulesets.uro_basic.ruleset import UroBasic


class _Picky(UroBasic):
    id = "picky"

    def resolve_action(self, state: Any, action: Any, rng: Any) -> Any:
        if action.data.get("far"):
            raise ActionRefused("that is out of reach")
        return super().resolve_action(state, action, rng)

    def new_character(self, spec: CharSpec, rng: Any) -> Any:
        if spec.player and spec.data.get("level", 1) > 1:
            raise CharSpecError([SpecProblem(loc=["level"], message="players begin at 1")])
        return super().new_character(spec, rng)


def test_an_action_the_rules_refuse_commits_nothing() -> None:
    rules = _Picky()
    sides = [
        Combatant(
            actor_id=who, team=who, sheet=rules.new_character(CharSpec(), Rng(0)), is_pc=who == "me"
        )
        for who in ("me", "them")
    ]
    opened = open_fight(rules, sides, Rng(3), encounter_id="e")
    started, *turns = [e.payload for e in opened.events]
    foe = {"kind": "attack", "target_id": "them"}
    with pytest.raises(ChoiceRefused, match="out of reach"):
        take_turn(rules, started, turns, "me", TurnChoice(**foe, data={"far": True}))
    assert take_turn(rules, started, turns, "me", TurnChoice(**foe)).events


async def test_a_build_may_be_an_authors_and_not_a_players(
    store: PostgresEventStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setitem(registry._FACTORIES, "picky", lambda _config: _Picky())
    world = await store.create_world("Picky", ruleset_id="picky")
    home = world.main_branch_id
    veteran: dict[str, Any] = {"level": 3}
    assert not (await preview_character(store, branch_id=home, spec=veteran)).ok
    with pytest.raises(CharSpecError, match="begin at 1"):
        await start_campaign(
            store, world.world_id, home, participant_id="p", new_pc_name="Ada", spec=veteran
        )


async def test_a_suggested_build_is_its_authors(
    store: PostgresEventStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setitem(registry._FACTORIES, "picky", lambda _config: _Picky())
    world = await store.create_world("Picky", ruleset_id="picky")
    home = world.main_branch_id

    async def suggested(_branch: str) -> list[dict[str, Any]]:
        return [{"id": "pc:wren", "name": "Wren", "spec": {"level": 3}}]

    monkeypatch.setattr(store, "world_characters", suggested)
    c = await start_campaign(store, world.world_id, home, participant_id="p", character="pc:wren")
    assert await store.campaign_pc(c.campaign_id)
    assert (await preview_character(store, branch_id=home, spec={"level": 3})).ok
    assert not (await preview_character(store, branch_id=home, spec={"level": 4})).ok
