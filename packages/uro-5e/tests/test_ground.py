"""Where things are: walls, areas, cover, moving, holding on. One rule each, from the SRD."""

from __future__ import annotations

import pytest
from test_rules import R, hero, scene
from uro_5e import fight as fg
from uro_5e import grid
from uro_5e.bodies import from_character, from_monster, weapon_act
from uro_5e.compile import spell
from uro_5e.steps import legal, step
from uro_core.pipeline.encounter import open_fight
from uro_core.rulesets.base import CharSpec, Combatant
from uro_core.rulesets.rng import Rng

WALL = [(8, y) for y in range(0, 16)]

# --- areas and cover -------------------------------------------------------------------------


def test_an_area_doesnt_pass_through_a_wall() -> None:
    play, me, (near, far) = scene(hero("wizard", 5), "ogre", "ogre", d20s=[1, 1], apart=1)
    near.pos, far.pos = (6, 8), (9, 8)
    play.st.walls = WALL
    me.pos = (0, 8)
    step(play, me, "cast:fireball", None, {"at": [5, 9]})
    assert near.hp < near.max_hp and far.hp == far.max_hp


def test_cover_from_a_blast_is_measured_from_where_it_bursts() -> None:
    play, me, (between, ogre) = scene(hero("wizard", 5), "ogre", "ogre", d20s=[10, 10])
    me.pos, between.pos, ogre.pos = (1, 8), (8, 8), (12, 8)
    for o in (between, ogre):
        o.saves["dex"] = play._dc(me, spell("fireball"), 0) - 11  # a 10 is one short
    step(play, me, "cast:fireball", None, {"at": [12, 10]})
    assert ogre.max_hp - ogre.hp == 24  # no one between it and the burst: no +2


def test_fireball_burns_friends_too() -> None:
    play, me, _ = scene(hero("wizard", 5), "ogre", d20s=[1, 1], apart=9)
    play.st.bodies["pal"] = pal = from_monster("ogre", "pal", "pal", "ours")
    pal.pos = (14, 10)
    step(play, me, "cast:fireball", None, {"at": [14, 8]})
    assert pal.hp < pal.max_hp


@pytest.mark.parametrize("size", [1, 2, 3, 4])
def test_a_cone_is_as_big_for_a_big_creature(size: int) -> None:
    right = grid.area_cells({"shape": "cone", "size": 15}, (8, 6), (25, 6), size)
    left = grid.area_cells({"shape": "cone", "size": 15}, (8, 6), (0, 6), size)
    assert len(right) == len(left) == 7


def test_a_wall_of_fire_stands_and_burns_on_its_far_side_only() -> None:
    sheet = hero("druid", 7, spells=["wall-of-fire"])
    play, me, (in_it, beyond, before) = scene(sheet, "ogre", "ogre", "ogre", d20s=[1] * 4)
    in_it.pos, beyond.pos, before.pos = (12, 8), (14, 4), (10, 11)
    step(play, me, "cast:wall-of-fire", None, {"at": [12, 8]})
    (wall,) = play.st.zones
    assert len(wall.cells) == 12 and {c[0] for c in wall.cells} == {12}
    assert in_it.max_hp - in_it.hp == 15
    play.finish(beyond)
    play.finish(before)
    assert beyond.max_hp - beyond.hp == 15 and before.hp == before.max_hp


def test_a_wall_of_force_blocks_and_runs_where_it_is_told() -> None:
    sheet = hero("wizard", 9, spells=["wall-of-force"])
    play, me, (ogre,) = scene(sheet, "ogre", apart=8)
    step(play, me, "cast:wall-of-force", None, {"at": [9, 8], "along": [9, 0]})
    assert play.cover(me, ogre) == 99


# --- moving ----------------------------------------------------------------------------------


def test_no_one_cuts_the_corner_of_a_wall() -> None:
    play, me, _ = scene(hero("fighter"), "ogre", apart=15)
    play.st.walls = [(6, 8)]
    assert play.reachable(me, 5).keys() == {(5, 8), (4, 7), (4, 8), (4, 9), (5, 7), (5, 9)}


def test_a_shark_is_slow_on_land() -> None:
    play, _, (shark,) = scene(hero("fighter"), "giant-shark")
    assert play.speed(shark) == shark.speeds["walk"] < 60


def test_the_frightened_dont_go_nearer_and_a_wall_hides_the_fear() -> None:
    play, me, (ogre,) = scene(hero("fighter"), "ogre", apart=5)
    play.afflict(me, "frightened", ogre, {})
    assert min(play.gap(me, ogre) for me.pos in play.reachable(me, 30)) == 25
    me.pos = (5, 8)
    assert play.afraid(me)
    play.st.walls = WALL
    assert not play.afraid(me)


def test_speed_0_is_speed_0_whatever_you_dash() -> None:
    play, me, (ogre,) = scene(hero("fighter"), "ogre")
    step(play, me, "dash", None, {})
    play.afflict(me, "grappled", ogre, {}, escape={"dc": 15, "skill": "athletics"})
    assert play.left(me) == 0
    with pytest.raises(fg.Refused, match="Speed is 0"):
        step(play, me, "move", None, {"to": [4, 8]})
    me.flags["dodge"] = True
    assert not play.dodging(me)


def test_the_fallen_can_be_stepped_over_but_not_stood_on() -> None:
    play, me, _ = scene(hero("fighter"), "ogre", apart=15)
    play.st.bodies["pal"] = pal = from_character(hero("wizard"), "pal", "ours")
    pal.is_pc, pal.hp, pal.pos = True, 0, (4, 8)
    with pytest.raises(fg.Refused, match="can't get to"):
        step(play, me, "move", None, {"to": [4, 8]})
    step(play, me, "move", None, {"to": [3, 8]})


# --- holding on ------------------------------------------------------------------------------


def _held(size_up: str = "ogre") -> tuple[fg.Play, fg.Body, fg.Body]:
    play, me, (foe,) = scene(hero("fighter", 5), size_up, d20s=[1])
    me.sheet["weapons"], me.sheet["wielded"] = ["longsword"], None
    step(play, me, "grapple", "foe0", {})
    assert play.is_(foe, "grappled")
    return play, me, foe


def test_dragging_someone_costs_twice() -> None:
    play, me, foe = _held()
    step(play, me, "move", None, {"to": [2, 8]})
    assert me.moved == 30 and play.gap(me, foe) == 5
    with pytest.raises(fg.Refused):
        step(play, me, "move", None, {"to": [1, 8]})


def test_a_grapple_ends_when_the_grappler_cant_hold_or_is_moved_off() -> None:
    play, me, foe = _held()
    play.afflict(me, "stunned", foe, {})
    assert not play.is_(foe, "grappled")
    play, me, foe = _held()
    play.shove(foe, me, 10)
    assert not play.is_(foe, "grappled")


def test_letting_go_and_needing_the_hand() -> None:
    play, me, foe = _held()
    me.sheet["weapons"].append("greatsword")
    with pytest.raises(fg.Refused, match="release them first"):
        step(play, me, "attack", "foe0", {"weapon": "greatsword"})
    assert "release" in {a.kind for a in legal(play, me)}
    step(play, me, "release", "foe0", {})
    assert not play.is_(foe, "grappled")
    with pytest.raises(fg.Refused, match="that is you"):
        step(play, me, "grapple", "me", {})


# --- weapons ---------------------------------------------------------------------------------


def test_two_light_weapons_give_one_extra_attack() -> None:
    sheet = hero("fighter", 1, weapons=["dagger", "scimitar"], masteries=["scimitar"])
    sheet["weapons"], sheet["masteries"] = ["scimitar", "dagger"], ["scimitar"]  # Nick
    play, me, _ = scene(sheet, "hill-giant", d20s=[15] * 4)
    step(play, me, "attack", "foe0", {"weapon": "scimitar"})
    assert len(play.rolls["me"]) == 2
    with pytest.raises(fg.Refused, match="already this turn"):
        step(play, me, "offhand", "foe0", {})


def test_one_dagger_is_not_two() -> None:
    sheet = hero("fighter")
    sheet["weapons"], sheet["masteries"] = ["dagger"], ["dagger"]
    play, me, _ = scene(sheet, "hill-giant", d20s=[15] * 4)
    step(play, me, "attack", "foe0", {"weapon": "dagger"})
    assert len(play.rolls["me"]) == 1
    with pytest.raises(fg.Refused, match="a second Light weapon"):
        step(play, me, "offhand", "foe0", {})


def test_cleave_carries_on_past_the_fallen() -> None:
    sheet = hero("fighter")
    sheet["weapons"], sheet["masteries"] = ["greataxe"], ["greataxe"]
    play, me, (one, two) = scene(sheet, "goblin-warrior", "goblin-warrior", d20s=[19, 19], other=9)
    two.pos = (6, 9)
    step(play, me, "attack", "foe0", {"weapon": "greataxe"})
    assert one.dead and two.hp < two.max_hp


def test_a_crossbow_is_loaded_once_an_action() -> None:
    sheet = hero("fighter", 5)
    sheet["weapons"] = ["heavy-crossbow"]
    play, me, _ = scene(sheet, "hill-giant", d20s=[15] * 4, apart=6)
    step(play, me, "attack", "foe0", {"weapon": "heavy-crossbow"})
    assert len(play.rolls["me"]) == 1
    with pytest.raises(fg.Refused, match="takes time to load"):
        step(play, me, "attack", "foe0", {"weapon": "heavy-crossbow"})


def test_weapon_numbers_in_the_corners() -> None:
    sheet = hero("fighter")
    me = from_character(sheet, "me", "x")
    me.sheet["shield"] = False
    dart, spear, blowgun = (weapon_act(me, w) for w in ("dart", "spear", "blowgun"))
    assert dart.attack and dart.attack["kind"] == "ranged"
    assert spear.attack and spear.hit[0]["dice"] == "1d8+3"
    assert spear.attack["thrown"] == "1d6+3"
    assert blowgun.hit[0]["dice"] == "1"
    assert (weapon_act(me, "dagger", offhand=True).attack or {})["kind"] == "both"


def test_a_two_handed_weapon_leaves_no_arm_for_a_shield() -> None:
    sheet = hero("fighter") | {"shield": True, "weapons": ["longsword", "greatsword"]}
    sheet["wielded"] = "longsword"
    play, me, _ = scene(sheet, "ogre")
    before = me.ac
    step(play, me, "attack", "foe0", {"weapon": "greatsword"})
    assert me.ac == before - 2


# --- helping, hiding, dying ------------------------------------------------------------------


def test_help_distracts_a_foe_beside_you_or_steadies_the_fallen() -> None:
    play, me, (ogre,) = scene(hero("fighter", 5), "ogre", d20s=[15])
    play.st.bodies["pal"] = pal = from_character(hero("wizard"), "pal", "ours")
    pal.is_pc, pal.pos = True, (5, 9)
    with pytest.raises(fg.Refused, match="distracting a foe"):
        step(play, me, "help", "pal", {})
    step(play, me, "help", "foe0", {})
    strike = weapon_act(me, "unarmed")
    assert play.edge(pal, ogre, strike, False, 5) == (True, False)
    pal.hp, me.action = 0, 1
    step(play, me, "help", "pal", {})
    assert pal.stable


def test_hiding_ends_in_plain_sight_and_searching_finds() -> None:
    play, me, (ogre,) = scene(hero("rogue", 5), "ogre", d20s=[19, 20], apart=6)
    step(play, me, "hide", None, {})
    assert "hidden" not in me.flags  # nowhere to hide in the open
    play.st.walls, me.action = WALL, 1
    step(play, me, "hide", None, {})
    assert me.flags["hidden"] >= 15
    play.st.walls = []
    play.finish(me)
    assert "hidden" not in me.flags
    ogre.flags["hidden"], me.action = 5, 1
    assert "search" in {a.kind for a in legal(play, me)}
    step(play, me, "search", None, {})
    assert "hidden" not in ogre.flags


def test_who_wakes_is_still_on_the_ground() -> None:
    play, me, _ = scene(hero("fighter"), "ogre", apart=5)
    play.hurt(me, [(me.hp, "fire")], None)
    play.mend(me, 5)
    assert me.up and play.is_(me, "prone")


def test_a_20_on_a_death_save_keeps_the_turn() -> None:
    sheet = hero("fighter", 5)
    pc = Combatant(actor_id="a:pc", team="x", sheet=sheet, is_pc=True)
    pal = Combatant(actor_id="a:pal", team="x", sheet=hero("cleric", 5))
    foe = R.new_character(CharSpec(data={"monster": "hill-giant"}), Rng(0))
    for seed in range(400):
        s = open_fight(
            R,
            [pc.model_copy(update={"sheet": {**sheet, "hp": 0}}), pal,
             Combatant(actor_id="a:foe", team="y", sheet=foe)],
            Rng(seed), encounter_id="e:1",
        )  # fmt: skip
        if s.outcome is None and s.waiting_on == "a:pc":
            break
    assert s.waiting_on == "a:pc" and {"stand", "attack", "move"} & {
        a.kind for a in s.legal_actions
    }


def test_a_blow_can_be_meant_to_knock_out() -> None:
    play, me, (goblin,) = scene(hero("fighter"), "goblin-warrior", d20s=[15], other=9)
    step(play, me, "attack", "foe0", {"nonlethal": True})
    assert goblin.out and not goblin.dead and goblin.hp == 1 and play.over()


def test_deflecting_comes_before_resistance() -> None:
    play, me, (ogre,) = scene(hero("monk", 5), "ogre", other=1)
    play.lend(me, me, "x", [{"k": "resist", "type": "bludgeoning"}], {})
    me.flags["hit_by"] = "foe0"
    off = 1 + me.mod("dex") + 5
    assert play.hurt(me, [(20, "bludgeoning")], ogre) == (20 - off) // 2


def test_concentration_can_be_let_go() -> None:
    play, me, _ = scene(hero("cleric", 3, spells=["bless"]), "ogre", apart=5)
    step(play, me, "cast:bless", "me", {})
    step(play, me, "end-spell", None, {})
    assert not me.conc and not play.eff(me, "Bless")
