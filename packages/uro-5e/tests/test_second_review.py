"""What the live run and the second review of 2027-01-01 found, one case each."""

from __future__ import annotations

from typing import Any

import pytest
from test_rules import R, hero, scene
from uro_5e import Fifth
from uro_5e import fight as fg
from uro_5e.bodies import from_monster, weapon_act
from uro_5e.items import item
from uro_5e.steps import step
from uro_core.rulesets.base import (
    Action,
    CharSpec,
    CharSpecError,
    Combatant,
    EncounterCtx,
    EncounterOutcome,
)
from uro_core.rulesets.rng import Rng


def player(config: dict[str, Any] | None = None, **spec: Any) -> dict[str, Any]:
    return Fifth(config).new_character(CharSpec(data=spec, player=True), Rng(0))


@pytest.mark.parametrize("apart", [1, 2, 3, 4, 5, 8])
def test_a_fireball_at_someone_spares_its_caster(apart: int) -> None:
    play, me, (foe,) = scene(hero("wizard", 5, spells=["fireball"]), "ogre", apart=apart)
    step(play, me, "cast:fireball", "foe0", {})
    assert foe.hp < foe.max_hp and me.hp == me.max_hp


def test_it_spares_a_friend_when_it_can() -> None:
    play, me, (foe,) = scene(hero("wizard", 5, spells=["fireball"]), "ogre", apart=10)
    pal = from_monster("knight", "pal", "pal", "ours")
    pal.pos = (foe.pos[0] - 1, foe.pos[1])
    play.st.bodies["pal"] = pal
    step(play, me, "cast:fireball", "foe0", {})
    assert foe.hp < foe.max_hp and pal.hp == pal.max_hp


def test_a_spot_asked_for_is_the_spot() -> None:
    play, me, (foe,) = scene(hero("wizard", 5, spells=["fireball"]), "ogre", apart=2)
    step(play, me, "cast:fireball", None, {"at": list(foe.pos)})
    assert me.hp < me.max_hp


def test_a_players_character_is_no_stat_block() -> None:
    with pytest.raises(CharSpecError, match="has a class"):
        player(monster="tarrasque", count=12)
    assert player({"play_monsters": True}, monster="goblin-warrior")["monster"]
    # what the world's author or the engine makes is theirs to choose
    assert R.new_character(CharSpec(data={"monster": "ogre"}), Rng(0))["monster"] == "ogre"


def test_a_start_where_things_come_from_the_story() -> None:
    strict = {"add_items": False}
    for more in ({"items": ["staff-of-power"]}, {"armor": "plate-armor"}):
        with pytest.raises(CharSpecError):
            player(strict, **{"class": "fighter"}, **more)
        player(**{"class": "fighter"}, **more)
        # a character the world suggests may bring what its author gave it
        Fifth(strict).new_character(CharSpec(data={"class": "fighter", **more}), Rng(0))
    assert player(strict, **{"class": "fighter"}, weapons=["longsword"])["armor"] == "chain-mail"


def test_a_shield_is_someones_own() -> None:
    sheet = hero("fighter")
    assert not sheet["shield"]
    with pytest.raises(CharSpecError, match="you have none"):
        R.answer_choice(sheet, "equipment", {"shield": True})
    got = R.answer_choice(sheet, "equipment", {"add": "shield"})
    off = R.answer_choice(got, "equipment", {"shield": False})
    assert R.answer_choice(off, "equipment", {"shield": True})["shield"]
    gone = R.answer_choice(got, "equipment", {"drop": "shield"})
    with pytest.raises(CharSpecError):
        R.answer_choice(gone, "equipment", {"shield": True})


def test_a_magic_sword_from_the_start() -> None:
    sheet = hero("fighter", weapons=["mace"], items=["weapon-1@longsword"])
    assert "longsword" in sheet["weapons"]
    sheet = R.answer_choice(sheet, "equipment", {"wield": "longsword"})
    _, me, _ = scene(sheet, "ogre")
    plain = scene(hero("fighter", weapons=["longsword"]), "ogre")[1]
    mine, theirs = (weapon_act(b, "longsword").attack for b in (me, plain))
    assert mine and theirs and mine["bonus"] == theirs["bonus"] + 1
    assert item("weapon-9@longsword") is None and item("weapon-1@sandwich") is None


def test_what_never_happened_is_said() -> None:
    play, me, (foe,) = scene(hero("wizard", 5, spells=["misty-step"]), "commoner", d20s=[19])
    foe.hp = 1
    asked = [
        {"kind": "cast:fire-bolt", "target_id": "foe0"},
        {"kind": "cast:misty-step"},
        {"kind": "end"},
    ]
    R._steps(play, me, asked)
    assert play.over() and me.sheet["slots"]["2"] == 3
    assert [x for x in play.log if "never got to" in x] == [
        "me never got to cast:misty-step: the fight is over"
    ]


def test_both_dice_are_shown() -> None:
    play, me, _ = scene(hero("wizard", 5), "ogre", d20s=[16, 4])  # a foe beside: Disadvantage
    step(play, me, "cast:fire-bolt", "foe0", {})
    (roll,) = play.rolls["me"]
    assert roll["dice"] == [16, 4] and roll["kept"] == 4 and roll["with"] == "Disadvantage"
    play, me, _ = scene(hero("fighter"), "ogre", d20s=[16])
    step(play, me, "attack", "foe0", {})
    assert play.rolls["me"][0]["dice"] == [16] and "with" not in play.rolls["me"][0]


@pytest.mark.parametrize(
    ("level", "foe", "counts"),
    [(1, "commoner", 0), (1, "bandit", 1), (5, "guard", 1), (9, "guard", 0)],
)
def test_a_milestone_is_a_fight_worth_the_name(level: int, foe: str, counts: int) -> None:
    sides = [
        Combatant(actor_id="me", team="ours", sheet=hero("fighter", level), is_pc=True),
        Combatant(
            actor_id="them",
            team="theirs",
            sheet=R.new_character(CharSpec(data={"monster": foe}), Rng(0)),
        ),
    ]
    st = R.start_encounter(EncounterCtx(encounter_id="e", combatants=sides), Rng(1))
    them = st.bodies["them"]  # type: ignore[attr-defined]
    them.hp, them.out = 0, True
    over = EncounterOutcome(winner_team="ours", survivors=["me"])
    assert R.conclude_encounter(st, over, frozenset({"me"}))["me"]["wins"] == counts


def test_nobody_drinks_their_enemys_poison() -> None:
    play, me, (foe,) = scene(hero("rogue"), "ogre")
    me.sheet["pack"]["potion-of-poison"] = 1
    with pytest.raises(fg.Refused, match="won't take it"):
        step(play, me, "item:potion-of-poison", "foe0", {})
    assert foe.hp == foe.max_hp and me.sheet["pack"]["potion-of-poison"] == 1


def test_a_spell_that_lasts_is_not_paid_for_twice() -> None:
    sheet = hero("wizard", 3, spells=["mage-armor"])
    once = R.answer_choice(sheet, "cast", {"spell": "mage-armor"})
    with pytest.raises(CharSpecError, match="on you already"):
        R.answer_choice(once, "cast", {"spell": "mage-armor"})
    cast = next(c for c in R.pending_choices(hero("cleric")) if c.id == "cast")
    assert {o["spell"]: o["concentration"] for o in cast.options}["bless"]


def test_lists_have_an_end() -> None:
    with pytest.raises(ValueError, match="at most 60"):
        hero("fighter", weapons=["club"] * 61)
    sheet = R.answer_choice(hero("fighter"), "equipment", {"add": "ring-of-protection"})
    with pytest.raises(CharSpecError, match="already"):
        R.answer_choice(sheet, "equipment", {"add": "ring-of-protection"})


@pytest.mark.parametrize("class_", ["wizard", "rogue", "druid", "fighter"])
def test_looking_changes_nothing(class_: str) -> None:
    """What only reads a fight works on the fight itself, not on a copy."""
    sides = [
        Combatant(actor_id="me", team="ours", sheet=hero(class_, 7), is_pc=True),
        Combatant(
            actor_id="them",
            team="theirs",
            sheet=R.new_character(CharSpec(data={"monster": "ogre", "count": 3}), Rng(0)),
        ),
    ]
    rng = Rng(4)
    st: Any = R.start_encounter(EncounterCtx(encounter_id="e", combatants=sides), rng)
    for _ in range(12):
        who = R.current_actor(st)
        if who is None:
            break
        was = st.model_dump_json()
        R.legal_actions(st, who)
        R.fight_view(st)
        R.is_over(st)
        R.npc_action(st, who, Rng(0))
        assert st.model_dump_json() == was
        st, _ = R.resolve_action(st, Action(kind="turn", actor_id=who, data={"auto": True}), rng)
