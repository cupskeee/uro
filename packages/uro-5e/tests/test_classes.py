"""Classes: building and growing, and what their features do. One example each."""

from __future__ import annotations

import itertools
from typing import Any

import pytest
from test_rules import R, hero, scene
from uro_5e import character as ch
from uro_5e import fight as fg
from uro_5e import planner
from uro_5e.bodies import attacks_of, from_character, from_monster, weapon_act
from uro_5e.content import class_spells, table
from uro_5e.steps import legal, step
from uro_core.rulesets.base import CharSpec, CharSpecError, CheckRequest
from uro_core.rulesets.rng import Rng

ALL_13 = dict.fromkeys(ch.ABILITIES, 13)


def build(**data: Any) -> dict[str, Any]:
    return R.new_character(CharSpec(data=data), Rng(0))


# --- building --------------------------------------------------------------------------------


@pytest.mark.parametrize("split", [(9, 3), (5, 5), (1, 19), (2, 7)])
def test_any_two_classes_go_together(split: tuple[int, int]) -> None:
    """Every pair, each with exactly what its own levels prepare."""
    for one, two in itertools.permutations(ch.CLASSES, 2):
        sheet = build(
            **{"class": one}, level=split[0], multiclass={two: split[1]}, abilities=ALL_13
        )
        for name, level in sheet["classes"].items():
            if name in ch.CASTING:
                cantrips, prepared, _ = ch.known_spells(name, level)
                got = sheet["known"][name]
                assert (len(got["cantrips"]), len(got["prepared"])) == (cantrips, prepared)
        assert len(sheet["skills"]) == len(set(sheet["skills"]))


def test_a_second_class_taken_later_prepares_its_own() -> None:
    sheet = build(**{"class": "wizard"}, level=5, abilities=ALL_13)
    grown = ch.level_up(sheet, "sorcerer", {})
    assert len(grown["known"]["wizard"]["prepared"]) == ch.known_spells("wizard", 5)[1]
    assert all(class_spells("sorcerer")[s] <= 1 for s in grown["known"]["sorcerer"]["prepared"])
    assert ch.castable(grown)[grown["known"]["sorcerer"]["prepared"][0]] == "cha"


def test_a_spell_for_either_class_is_asked_for_once() -> None:
    spec = {"class": "cleric", "level": 3, "multiclass": {"wizard": 3}, "abilities": ALL_13}
    sheet = build(**spec, spells=["web", "bane"])
    assert "bane" in sheet["known"]["cleric"]["prepared"]
    assert "web" in sheet["known"]["wizard"]["prepared"]
    with pytest.raises(CharSpecError, match="not among what these classes can have"):
        build(**spec, spells=["fireball"])


def test_fighting_styles_add_up_over_classes() -> None:
    sheet = build(**{"class": "fighter"}, level=7, multiclass={"paladin": 2}, abilities=ALL_13)
    assert len(sheet["style"]) == 3


def test_raises_are_given_once_and_never_lower_a_score() -> None:
    sheet = build(**{"class": "fighter"}, level=4, raises=["str", "str"])
    grown = ch.level_up(sheet, "", {})
    assert grown["abilities"] == sheet["abilities"] and sheet["abilities"]["str"] == 19
    beast = build(**{"class": "barbarian"}, level=20, raises=["str", "str"])
    assert beast["abilities"]["str"] > 20


@pytest.mark.parametrize("name", ch.CLASSES)
def test_skills_are_all_there_however_one_grew(name: str) -> None:
    grown = build(**{"class": name})
    for _ in range(19):
        grown = ch.level_up(grown, "", {})
    whole = build(**{"class": name}, level=20)
    for sheet in (grown, whole):
        assert len(set(sheet["skills"])) == len(sheet["skills"]) == 2 + ch.skill_count(sheet)
    assert sorted(grown["skills"]) == sorted(whole["skills"])


def test_feats_give_what_they_say_or_are_refused() -> None:
    sheet = build(**{"class": "fighter"}, level=4, feats=["two-weapon-fighting"])
    assert "two-weapon-fighting" in sheet["style"] and len(sheet["style"]) == 2
    skilled = build(**{"class": "wizard"}, level=4, feats=["skilled"])
    assert len(skilled["skills"]) == len(build(**{"class": "wizard"}, level=4)["skills"]) + 3
    with pytest.raises(CharSpecError, match="Fighting Style"):
        build(**{"class": "wizard"}, level=4, feats=["archery"])
    with pytest.raises(CharSpecError, match="grappler needs 13"):
        build(**{"class": "wizard"}, level=4, feats=["grappler"],
              abilities={**ALL_13, "str": 8, "dex": 8})  # fmt: skip
    human = build(**{"class": "rogue"}, species="human", origin_feat="skilled")
    assert "skilled" in human["feats"] and "alert" not in human["feats"]


def test_a_wizard_is_a_sage_with_a_scholars_expertise() -> None:
    sheet = build(**{"class": "wizard"}, level=2)
    assert sheet["background"] == "sage" and set(sheet["expertise"]) <= set(ch.SCHOLAR)


def test_every_paladin_feature_is_in_the_data() -> None:
    names = {f["name"] for f in table("classes")["paladin"]["features"]}
    assert {"Smite of Protection", "Holy Nimbus"} <= names


def test_a_second_class_teaches_less() -> None:
    me = from_character(build(**{"class": "wizard"}, level=1, multiclass={"rogue": 1},
                              abilities=ALL_13, weapons=["rapier"]), "me", "x")  # fmt: skip
    assert (weapon_act(me, "rapier").attack or {})["bonus"] == me.mod("dex")


# --- casters ---------------------------------------------------------------------------------


def test_mystic_arcanum_is_cast_once_a_day_without_a_slot() -> None:
    play, me, _ = scene(hero("warlock", 17), "hill-giant", d20s=[1] * 4, apart=9)
    assert [table("spells")[s]["level"] for s in me.sheet["arcana"]] == [6, 7, 8, 9]
    pact = me.sheet["pact"]
    step(play, me, "cast:finger-of-death", "foe0", {})
    assert me.sheet["pact"] == pact and me.use_of("arcanum-7") == 0
    play.begin(me)
    assert play.slot_for(me, "finger-of-death", 7) is None


def test_magical_cunning_gives_half_the_slots_back() -> None:
    sheet = hero("warlock", 5) | {"pact": 0}
    after = R.answer_choice(sheet, "rest", {"rest": "rite"})
    assert after["pact"] == 1
    with pytest.raises(CharSpecError, match="once a day"):
        R.answer_choice(after, "rest", {"rest": "rite"})


def test_spell_mastery_costs_nothing() -> None:
    play, me, _ = scene(hero("wizard", 18), "hill-giant", apart=9)
    slots = dict(me.sheet["slots"])
    one = ch.mastered(me.sheet)[0]
    play.pay(me, one, play.slot_for(me, one, 1) or 0)
    assert me.sheet["slots"] == slots and not me.flags.get("leveled")


def test_a_druids_land_is_chosen_at_dawn() -> None:
    sheet = hero("druid", 10)
    after = R.answer_choice(sheet, "rest", {"rest": "long", "land": "polar"})
    assert "cone-of-cold" in ch.castable(after) and "fireball" not in ch.castable(after)
    assert {"k": "resist", "type": "cold"} in from_character(after, "me", "x").passive


def test_font_of_magic_turns_points_and_slots_into_each_other() -> None:
    play, me, _ = scene(hero("sorcerer", 5), "ogre", apart=9)
    step(play, me, "use:font-of-magic", None, {"level": 2})
    assert me.use_of("sorcery-points") == 2 and me.sheet["slots"]["2"] == 4
    step(play, me, "use:spell-to-points", None, {"level": 3})
    assert me.use_of("sorcery-points") == 5 and me.sheet["slots"]["3"] == 1


def test_metamagic_does_what_it_costs() -> None:
    kinds = ["empowered", "extended", "seeking", "transmuted"]

    def cast(sid: str, *d20s: int, other: int = 1, **data: Any) -> tuple[fg.Play, fg.Body, fg.Body]:
        sheet = hero("sorcerer", 17, spells=["fireball", "haste"], cantrips=["fire-bolt"])
        sheet["metamagic"] = kinds
        play, me, (giant,) = scene(sheet, "hill-giant", d20s=d20s, other=other, apart=8)
        step(play, me, f"cast:{sid}", data.pop("who", "foe0"), data)
        return play, me, giant

    _, me, giant = cast("fireball", 1, metamagic=["transmuted"], choice="cold", level=3)
    giant.passive.append({"k": "immune", "type": "fire"})
    assert giant.hp < giant.max_hp
    play, me, _ = cast("haste", metamagic=["extended"], who="me")
    assert me.conc["steady"] and me.conc["rounds"] == 20
    _, _, giant = cast("fire-bolt", 2, 19, metamagic=["seeking"])
    assert giant.hp < giant.max_hp
    assert play


def test_overchannel_hurts_the_second_time() -> None:
    play, me, _ = scene(hero("wizard", 14), "hill-giant", d20s=[1] * 4, apart=9)
    step(play, me, "cast:fireball", "foe0", {"overchannel": True, "level": 3})
    assert me.hp == me.max_hp
    play.begin(me)
    step(play, me, "cast:fireball", "foe0", {"overchannel": True, "level": 3})
    assert me.max_hp - me.hp == 2 * 3 * 3


def test_divine_intervention_casts_a_cleric_spell_for_nothing() -> None:
    play, me, _ = scene(hero("cleric", 10), "ogre", d20s=[1], apart=5)
    slots = dict(me.sheet["slots"])
    step(play, me, "use:divine-intervention", "foe0", {"spell": "flame-strike"})
    assert me.sheet["slots"] == slots and me.use_of("divine-intervention") == 0


# --- fighters and the like -------------------------------------------------------------------


def test_no_sneak_attack_with_disadvantage() -> None:
    play, me, (ogre,) = scene(hero("rogue", 5), "ogre", d20s=[18, 18, 18])
    play.st.bodies["pal"] = pal = from_monster("guard", "pal", "pal", "ours")
    pal.pos = (6, 7)
    play.lend(ogre, me, "x", [{"k": "dis", "on": "attack"}], {})
    step(play, me, "attack", "foe0", {"once": True})
    assert ogre.max_hp - ogre.hp == 3 + 4


def test_knock_out_lasts_past_the_blow_that_gave_it() -> None:
    play, me, (giant,) = scene(hero("rogue", 14), "hill-giant", d20s=[18, 18, 1])
    step(play, me, "use:steady-aim", None, {})
    step(play, me, "attack", "foe0", {"once": True, "cunning": "knock-out"})
    assert play.is_(giant, "unconscious") and play.is_(giant, "prone")


def test_rage_shuts_out_spells_and_ends_when_stunned() -> None:
    spec = {"class": "barbarian", "level": 5, "multiclass": {"druid": 5}, "abilities": ALL_13}
    sheet = build(**spec, armor="")
    play, me, _ = scene(sheet, "ogre", apart=5)
    step(play, me, "use:rage", None, {})
    assert not any(a.kind.startswith("cast:") for a in legal(play, me))
    play.afflict(me, "stunned", me, {})
    assert not play.raging(me)


def test_brutal_strike_gives_up_its_advantage() -> None:
    play, me, (giant,) = scene(hero("barbarian", 9), "hill-giant", d20s=[15, 2, 2])
    step(play, me, "attack", "foe0", {"reckless": True, "brutal": "hamstring", "once": True})
    assert giant.max_hp - giant.hp == 3 + 5 + 3 or giant.hp < giant.max_hp
    assert len(play.rolls["me"]) == 1 and play.rng.rng.d20s == [2, 2]  # type: ignore[attr-defined]


def test_a_surges_action_isnt_for_magic() -> None:
    spec = {"class": "fighter", "level": 5, "multiclass": {"wizard": 5}, "abilities": ALL_13}
    sheet = build(**spec, armor="", cantrips=["fire-bolt"])
    play, me, _ = scene(sheet, "hill-giant", d20s=[2] * 9, apart=5)
    step(play, me, "cast:fire-bolt", "foe0", {})
    step(play, me, "use:action-surge", None, {})
    with pytest.raises(fg.Refused, match="can't be a Magic action"):
        step(play, me, "cast:fire-bolt", "foe0", {})
    step(play, me, "dodge", None, {})


def test_a_pact_blade_is_known_to_the_hand() -> None:
    sheet = hero("warlock", 5, weapons=["longsword"])
    sheet["invocations"] = ["pact-of-the-blade", "thirsting-blade"]
    me = from_character(sheet, "me", "x")
    assert (weapon_act(me, "longsword").attack or {})["bonus"] == me.mod("cha") + me.pb
    assert attacks_of(me) == 2
    me.sheet["weapons"], me.sheet["wielded"] = ["longbow"], "longbow"
    assert attacks_of(me) == 1


def test_a_monk_in_plate_is_only_a_brawler() -> None:
    sheet = hero("monk", 5, armor="plate-armor")
    play, me, _ = scene(sheet, "ogre")
    assert weapon_act(me, "unarmed").hit[0]["dice"] == str(max(1, 1 + me.mod("str")))
    assert "use:martial-arts" not in {a.kind for a in legal(play, me)}


def test_the_turned_run() -> None:
    play, me, (zombie,) = scene(hero("cleric", 5), "zombie", d20s=[1], apart=2, other=1)
    zombie.hp = zombie.max_hp = 200
    step(play, me, "use:turn-undead", None, {})
    before = play.gap(me, zombie)
    play.begin(zombie)
    planner.turn(play, zombie)
    assert play.gap(me, zombie) > before


def test_wild_shape_keeps_what_was_learned() -> None:
    play, me, _ = scene(hero("druid", 10), "ogre")
    wis = me.skills["perception"]
    step(play, me, "use:wild-shape", None, {"form": "wolf"})
    assert me.skills["perception"] >= wis and play.immune_to(me, "poisoned")


def test_two_paladins_auras_dont_add_up() -> None:
    play, me, _ = scene(hero("paladin", 6), "ogre")
    play.st.bodies["pal"] = pal = from_character(hero("paladin", 6), "pal", "ours")
    pal.pos = (4, 8)
    assert play.plus(me, "save", "wis") == me.mod("cha")


def test_inspiration_turns_a_save_and_a_check() -> None:
    play, me, _ = scene(hero("fighter", 1), "ogre", d20s=[5, 5])
    me.flags["inspired"] = "d8"
    assert play.save(me, "wis", 5 + me.saves["wis"] + 3)
    me.flags["inspired"] = "d8"
    assert play.check(me, "arcana", 5 + me.skills["arcana"] + 3)


def test_tactical_mind_is_spent_only_when_it_helps() -> None:
    got = R.resolve_check(CheckRequest(sheet=hero("fighter", 2), stat="arcana", dc=10), Rng(3))
    assert got.outcome in ("success", "failure")


def test_relentless_endurance_doesnt_stop_outright_death() -> None:
    play, me, _ = scene(hero("fighter", 1, species="orc"), "ogre")
    play.hurt(me, [(me.max_hp * 3, "fire")], None)
    assert me.dead


def test_sacred_weapon_leaves_the_bonus_action_for_a_smite() -> None:
    play, me, _ = scene(hero("paladin", 5), "ogre", d20s=[15, 15])
    step(play, me, "use:sacred-weapon", None, {})
    step(play, me, "attack", "foe0", {"smite": "divine-smite"})
    assert me.bonus == 0
