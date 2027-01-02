"""The rules, one worked example each: numbers taken from the SRD's own text, dice loaded."""

from __future__ import annotations

from collections.abc import Sequence
from typing import Any

import pytest
from uro_5e import Fifth
from uro_5e import character as ch
from uro_5e import fight as fg
from uro_5e.bodies import Body, from_character, from_monster, weapon_act
from uro_5e.compile import spell
from uro_5e.planner import _character, score, worth
from uro_5e.steps import step
from uro_core.pipeline.encounter import ChoiceRefused, TurnChoice, open_fight, take_turn
from uro_core.rulesets.base import CharSpec, CharSpecError, CheckRequest, Combatant
from uro_core.rulesets.rng import Rng

R = Fifth()


class Loaded(Rng):
    """Dice that fall as told: `d20s` in order, then 10; every other die shows `other`."""

    def __init__(self, d20s: Sequence[int] = (), other: int = 3) -> None:
        super().__init__(0)
        self.d20s, self.other = list(d20s), other

    def d20(self) -> int:
        return self.d20s.pop(0) if self.d20s else 10

    def die(self, sides: int) -> int:
        return min(sides, self.other)

    def roll(self, n: int, sides: int) -> int:
        return n * self.die(sides)


def hero(class_: str, level: int = 1, **more: Any) -> dict[str, Any]:
    sheet = R.new_character(CharSpec(data={"class": class_, "level": level, **more}), Rng(0))
    sheet["inspiration"] = False
    return sheet


def scene(
    sheet: dict[str, Any], *foes: str, d20s: Sequence[int] = (), other: int = 3, apart: int = 1
) -> tuple[fg.Play, Body, list[Body]]:
    """A hero and some creatures `apart` squares away on open ground, the hero's turn begun."""
    st = fg.Fight(encounter_id="t")
    me = from_character(sheet, "me", "ours")
    me.is_pc, me.pos = True, (5, 8)
    st.bodies["me"] = me
    for i, name in enumerate(foes):
        b = from_monster(name, f"foe{i}", f"foe{i}", "theirs")
        b.pos = (5 + apart, 8 + 2 * i)
        st.bodies[b.id] = b
    st.order = list(st.bodies)
    play = fg.Play(st, Loaded(d20s, other))
    play.begin(play.b("me"))
    return play, play.b("me"), [play.b(f"foe{i}") for i in range(len(foes))]


# --- attacks -------------------------------------------------------------------------------


def test_an_attack_adds_ability_and_proficiency_against_armour_class() -> None:
    # Fighter 1, Str 17 (+3), proficiency +2, a Greatsword for 2d6 + 3; a guard has AC 16
    play, me, (foe,) = scene(hero("fighter"), "guard", d20s=[11])
    step(play, me, "attack", "foe0", {})
    assert foe.hp == foe.max_hp - (3 + 3 + 3)  # 11 + 5 meets 16; dice show 3


def test_a_natural_20_doubles_the_dice_not_the_bonus() -> None:
    play, me, (foe,) = scene(hero("fighter"), "ogre", d20s=[20])
    step(play, me, "attack", "foe0", {})
    assert foe.hp == foe.max_hp - (4 * 3 + 3)


def test_a_natural_1_always_misses_and_graze_still_hurts() -> None:
    play, me, (foe,) = scene(hero("fighter"), "commoner", d20s=[1])
    step(play, me, "attack", "foe0", {})
    assert foe.hp == foe.max_hp - 3  # Graze: the Strength modifier


def test_advantage_and_disadvantage_cancel() -> None:
    play, me, (foe,) = scene(hero("fighter"), "guard", d20s=[5, 19])
    play.fell(foe, me)  # Prone: Advantage from within 5 feet
    play.lend(foe, me, "x", [{"k": "dis", "on": "attack"}], {})
    step(play, me, "attack", "foe0", {})
    assert play.rng.rng.d20s == [19]  # type: ignore[attr-defined]  # one die only


def test_resistance_halves_vulnerability_doubles_immunity_stops() -> None:
    play, me, (skeleton,) = scene(hero("fighter"), "skeleton")
    assert play.hurt(skeleton, [(5, "bludgeoning")], me) == 10
    assert play.hurt(skeleton, [(5, "poison")], me) == 0
    play2, me2, _ = scene(hero("barbarian"), "guard")
    step(play2, me2, "use:rage", None, {})
    assert play2.hurt(me2, [(9, "slashing"), (4, "fire")], None) == 4 + 4


def test_opportunity_attacks_and_disengage() -> None:
    play, me, (foe,) = scene(hero("fighter"), "guard", d20s=[19])
    play.walk(me, (1, 8), 30)
    assert foe.reaction is False and me.hp < me.max_hp
    play, me, (foe,) = scene(hero("fighter"), "guard", d20s=[19])
    step(play, me, "disengage", None, {"to": None, "stay": True})
    play.walk(me, (1, 8), 30)
    assert foe.reaction is True and me.hp == me.max_hp


def test_shield_turns_a_near_hit_and_costs_a_slot() -> None:
    sheet = hero("wizard")
    play, me, (foe,) = scene(sheet, "guard", d20s=[10])
    before = me.sheet["slots"]["1"]
    strike = play._melee(foe)
    assert strike and not play.attack(foe, me, strike)  # 10 + 3 = 13 against 11, then 16
    assert me.sheet["slots"]["1"] == before - 1 and me.reaction is False


# --- saves, spells, concentration ----------------------------------------------------------


def test_fireball_is_one_roll_for_everyone_half_on_a_save() -> None:
    play, me, (a, b) = scene(hero("wizard", 5), "ogre", "ogre", d20s=[1, 20], apart=9)
    b.pos = (15, 9)
    step(play, me, "cast:fireball", "foe0", {})
    assert a.max_hp - a.hp == 24 and b.max_hp - b.hp == 12
    assert me.sheet["slots"]["3"] == 1


def test_a_higher_slot_adds_its_dice() -> None:
    play, me, (a,) = scene(hero("wizard", 7), "hill-giant", d20s=[1], apart=9)
    step(play, me, "cast:fireball", "foe0", {"level": 4})
    assert a.max_hp - a.hp == 27


@pytest.mark.parametrize(("level", "dice"), [(1, 1), (5, 2), (11, 3), (17, 4)])
def test_a_cantrip_grows_with_the_caster(level: int, dice: int) -> None:
    play, me, (a,) = scene(
        hero("sorcerer", level, cantrips=["ray-of-frost"]), "hill-giant", d20s=[19], apart=9
    )
    step(play, me, "cast:ray-of-frost", "foe0", {})
    assert a.max_hp - a.hp == 3 * dice


def test_eldritch_blast_makes_more_beams() -> None:
    play, me, (_a,) = scene(hero("warlock", 11), "hill-giant", d20s=[19] * 3, apart=9)
    step(play, me, "cast:eldritch-blast", "foe0", {})
    assert len(play.rolls["me"]) == 3


def test_magic_missile_never_misses() -> None:
    play, me, (a,) = scene(hero("wizard"), "ogre", apart=9)
    step(play, me, "cast:magic-missile", "foe0", {})
    assert a.max_hp - a.hp == 3 * (3 + 1)


def test_hold_person_holds_only_people_and_a_save_each_turn_ends_it() -> None:
    sheet = hero("cleric", 3, spells=["hold-person", "bless"])
    play, me, (wolf,) = scene(dict(sheet), "wolf", d20s=[1], apart=5)
    step(play, me, "cast:hold-person", "foe0", {})
    assert not play.is_(wolf, "paralyzed")
    play, me, (guard,) = scene(sheet, "guard", d20s=[1, 1, 20], apart=5)
    step(play, me, "cast:hold-person", "foe0", {})
    assert play.is_(guard, "paralyzed") and me.conc["spell"] == "hold-person"
    play.finish(guard)
    assert play.is_(guard, "paralyzed")
    play.finish(guard)
    assert not play.is_(guard, "paralyzed")


def test_damage_can_break_concentration_and_the_spell_ends_with_it() -> None:
    sheet = hero("cleric", 3, spells=["hold-person", "bless"])
    play, me, (guard,) = scene(sheet, "guard", d20s=[1, 2], apart=5)
    step(play, me, "cast:hold-person", "foe0", {})
    play.hurt(me, [(8, "fire")], guard)  # DC 10, a 2 fails
    assert not me.conc and not play.is_(guard, "paralyzed")


def test_only_one_spell_is_concentrated_on() -> None:
    sheet = hero("cleric", 3, spells=["hold-person", "bless"])
    play, me, (guard,) = scene(sheet, "guard", d20s=[1], apart=5)
    step(play, me, "cast:hold-person", "foe0", {})
    me.action, me.flags = 1, {}
    step(play, me, "cast:bless", "me", {})
    assert me.conc["spell"] == "bless" and not play.is_(guard, "paralyzed")


def test_a_zone_burns_who_ends_a_turn_in_it_once_a_turn() -> None:
    sheet = hero("cleric", 5)
    play, me, (ogre,) = scene(sheet, "ogre", d20s=[1, 1], apart=2)
    step(play, me, "cast:spirit-guardians", None, {})
    play.finish(ogre)
    assert ogre.max_hp - ogre.hp == 9
    assert play.speed(ogre) == 20  # halved from 40


def test_one_slot_a_turn() -> None:
    play, me, _ = scene(hero("cleric", 5, spells=["healing-word", "bless"]), "ogre", apart=5)
    step(play, me, "cast:healing-word", "me", {})
    with pytest.raises(fg.Refused, match="one spell slot a turn"):
        step(play, me, "cast:bless", "me", {})


def test_silence_stops_a_spoken_spell() -> None:
    play, me, _ = scene(hero("wizard", 5), "ogre", apart=5)
    play.lay(me, spell("silence"), 2, me.pos, me.pos)
    with pytest.raises(fg.Refused, match="can't cast here"):
        step(play, me, "cast:fireball", "foe0", {})


# --- dying ---------------------------------------------------------------------------------


def test_death_saves_three_of_a_kind_a_20_and_a_1() -> None:
    play, me, _ = scene(hero("fighter"), "guard", d20s=[10, 9, 1])
    play.hurt(me, [(me.hp, "fire")], None)
    assert me.hp == 0 and not me.dead
    for _ in range(3):
        play.death_save(me)
    assert me.dead  # one good; 9 is one bad, 1 is two
    play, me, _ = scene(hero("fighter"), "guard", d20s=[20])
    play.hurt(me, [(me.hp, "fire")], None)
    play.death_save(me)
    assert me.hp == 1


def test_massive_damage_kills_outright() -> None:
    play, me, _ = scene(hero("wizard"), "guard")
    play.hurt(me, [(me.max_hp * 2, "fire")], None)
    assert me.dead


# --- classes -------------------------------------------------------------------------------


def test_sneak_attack_once_a_turn_with_advantage() -> None:
    play, me, (ogre,) = scene(hero("rogue", 5), "ogre", d20s=[15, 15])
    step(play, me, "use:steady-aim", None, {})
    step(play, me, "attack", "foe0", {})
    # 1d6+4 and 3d6, then the Nick dagger's extra attack: 1d4 with no modifier
    assert ogre.max_hp - ogre.hp == (3 + 4) + 3 * 3 + 3


def test_divine_smite_spends_a_slot_and_the_bonus_action() -> None:
    play, me, (zombie,) = scene(hero("paladin", 5), "ogre-zombie", d20s=[15])
    me.sheet["uses"]["free:divine-smite"] = 0
    step(play, me, "attack", "foe0", {"smite": "divine-smite", "once": True})
    assert zombie.max_hp - zombie.hp == (3 + 4) + 2 * 3 + 3  # 2d8, and 1d8 against Undead
    assert me.bonus == 0 and me.sheet["slots"]["1"] == 3


def test_flurry_and_stunning_strike_spend_focus() -> None:
    play, me, (ogre,) = scene(hero("monk", 5), "ogre", d20s=[15, 1, 15, 15, 15])
    step(play, me, "attack", "foe0", {"weapon": "unarmed", "once": True})
    assert play.is_(ogre, "stunned") and me.use_of("focus") == 4
    step(play, me, "use:flurry", "foe0", {})
    assert me.use_of("focus") == 3


def test_action_surge_gives_one_more_action_once() -> None:
    play, me, _ = scene(hero("fighter", 5), "hill-giant", d20s=[15] * 4)
    step(play, me, "attack", "foe0", {})
    step(play, me, "use:action-surge", None, {})
    step(play, me, "attack", "foe0", {})
    assert len(play.rolls["me"]) == 4
    with pytest.raises(fg.Refused):
        step(play, me, "use:action-surge", None, {})


@pytest.mark.parametrize(("apart", "left"), [(1, 0), (30, 1)])
def test_a_fighter_on_its_own_keeps_a_surge_it_cannot_strike_with(apart: int, left: int) -> None:
    sheet = {**hero("fighter", 4), "weapons": ["greatsword"]}
    play, me, _ = scene(sheet, "hill-giant", d20s=[15] * 4, apart=apart)
    _character(play, me, play.foes(me))
    assert me.use_of("action-surge") == left


def test_wild_shape_keeps_hit_points_and_mind() -> None:
    play, me, _ = scene(hero("druid", 5), "ogre")
    hp, wis = me.hp, me.abilities["wis"]
    step(play, me, "use:wild-shape", None, {"form": "wolf"})
    assert (me.monster, me.hp, me.temp, me.abilities["wis"]) == ("wolf", hp, 5, wis)
    play.revert(me)
    assert me.monster == "" and me.hp == hp


def test_lay_on_hands_is_a_pool() -> None:
    play, me, _ = scene(hero("paladin", 5), "ogre")
    play.hurt(me, [(20, "fire")], None)
    step(play, me, "use:lay-on-hands", "me", {"amount": 12})
    assert me.hp == me.max_hp - 8 and me.use_of("lay-on-hands") == 13


# --- creatures -----------------------------------------------------------------------------


def test_legendary_resistance_turns_a_failed_save() -> None:
    play, _me, (dragon,) = scene(hero("wizard", 9), "adult-red-dragon", d20s=[1])
    assert play.save(dragon, "wis", 30) and dragon.use_of("legendary-resistance") == 2


def test_a_troll_grows_back_unless_burned() -> None:
    play, me, (troll,) = scene(hero("fighter"), "troll")
    play.hurt(troll, [(30, "slashing")], me)
    play.begin(troll)
    assert troll.hp == troll.max_hp - 15
    play.hurt(troll, [(10, "fire")], me)
    now = troll.hp
    troll.flags["no_regen"] = True
    play.begin(troll)
    assert troll.hp >= now


def test_a_group_is_one_person_with_many_bodies() -> None:
    pc = Combatant(actor_id="a:pc", team="x", sheet=hero("fighter", 5), is_pc=True)
    three = R.new_character(CharSpec(data={"monster": "goblin-warrior", "count": 3}), Rng(0))
    st = fg.build("e", [pc, Combatant(actor_id="a:g", team="y", sheet=three)], Rng(4), None)
    assert [b.id for b in st.bodies.values()] == ["a:pc", "a:g", "a:g#2", "a:g#3"]
    assert set(R.sheets(st)) == {"a:pc", "a:g"}


# --- the turn a player sends ---------------------------------------------------------------


def _open(seed: int = 1) -> tuple[Any, dict[str, Any], list[dict[str, Any]]]:
    pc = Combatant(actor_id="a:pc", team="x", sheet=hero("fighter", 5), is_pc=True)
    foe = Combatant(
        actor_id="a:foe",
        team="y",
        sheet=R.new_character(CharSpec(data={"monster": "ogre"}), Rng(0)),
    )
    s = open_fight(R, [pc, foe], Rng(seed), encounter_id="e:1")
    log = [e.payload for e in s.events if e.event_type == "EncounterTurnTaken"]
    return s, s.events[0].payload, log


def test_a_whole_turn_goes_as_one_choice() -> None:
    s, started, log = _open()
    you = next(p for p in s.view["people"] if p["actor"] == "a:pc")
    to = [you["at"][0], you["at"][1] - 1]
    steps = [
        {"kind": "move", "data": {"to": to}},
        {"kind": "attack", "target_id": "a:foe"},
        {"kind": "end"},
    ]
    after = take_turn(R, started, log, "a:pc", TurnChoice(kind="turn", data={"steps": steps}))
    assert after.outcome or after.waiting_on == "a:pc"


def test_a_turn_with_one_bad_step_is_refused_whole_in_words() -> None:
    _s, started, log = _open()
    steps = [{"kind": "attack", "target_id": "a:foe"}, {"kind": "cast:wish"}]
    with pytest.raises(ChoiceRefused, match=r"step 2 \(cast:wish\): you can't cast wish"):
        take_turn(R, started, log, "a:pc", TurnChoice(kind="turn", data={"steps": steps}))


# --- characters ----------------------------------------------------------------------------


@pytest.mark.parametrize("name", ch.CLASSES)
def test_growing_a_level_at_a_time_is_being_built_at_that_level(name: str) -> None:
    grown = ch.build(ch.Spec.model_validate({"class": name}), Rng(0))
    for _ in range(19):
        grown = ch.level_up(grown, "", {})
    whole = ch.build(ch.Spec.model_validate({"class": name, "level": 20}), Rng(0))
    for key in ("max_hp", "abilities", "slots", "pact", "uses", "feats"):
        assert grown[key] == whole[key], key


def test_the_numbers_of_a_known_character() -> None:
    # Fighter 1: 10 + Con; Str 15 + 2, Con 14 + 1 from Soldier; Chain Mail 16 and Defense
    sheet = hero("fighter")
    assert sheet["max_hp"] == 12 and sheet["abilities"]["str"] == 17
    reads = R.sheet_reads(sheet)
    assert reads["combat"]["ac"]["reads"] == "17"
    act = weapon_act(from_character(sheet, "me", "x"), "greatsword")
    assert act.attack and act.attack["bonus"] == 5 and act.hit[0]["dice"] == "2d6+3"


def test_multiclass_slots_follow_the_shared_table() -> None:
    scores = {"str": 13, "dex": 8, "con": 13, "int": 8, "wis": 13, "cha": 15}
    spec = {"class": "paladin", "level": 4, "multiclass": {"cleric": 3}, "abilities": scores}
    sheet = R.new_character(CharSpec(data=spec), Rng(0))
    assert sheet["slots"] == {"1": 4, "2": 3, "3": 2}  # caster level 2 + 3
    with pytest.raises(CharSpecError, match="wizard needs 13 in int"):
        R.new_character(CharSpec(data={**spec, "multiclass": {"wizard": 1}}), Rng(0))


@pytest.mark.parametrize(
    ("spec", "words"),
    [
        ({"class": "bardbarian"}, "one of barbarian"),
        ({"class": "fighter", "skills": ["arcana", "stealth", "religion"]}, "2 of them from"),
        ({"class": "wizard", "spells": ["wish"]}, "not among"),
        ({"class": "fighter", "feats": ["boon-of-fate"]}, "level 19"),
        ({"class": "fighter", "abilities": {"str": 25}}, "3 to 18"),
    ],
)
def test_a_build_the_rules_dont_allow_is_refused_in_words(spec: dict[str, Any], words: str) -> None:
    with pytest.raises(CharSpecError, match=words):
        R.new_character(CharSpec(data=spec), Rng(0))


def test_rests_give_back_what_they_should() -> None:
    sheet = hero("fighter", 5)
    sheet["hp"], sheet["uses"]["action-surge"], sheet["uses"]["second-wind"] = 10, 0, 0
    short = R.answer_choice(sheet, "rest", {"rest": "short"})
    assert (
        short["hp"] > 10
        and short["uses"]["action-surge"] == 1
        and short["uses"]["second-wind"] == 1
    )
    long = R.downtime(short, 1)
    assert long and long["hp"] == long["max_hp"] and long["uses"]["second-wind"] == 3


def test_a_check_uses_the_skill_and_shows_its_roll() -> None:
    sheet = hero("rogue")
    got = R.resolve_check(
        CheckRequest(sheet=sheet, stat="stealth", difficulty="hard"), Loaded([14])
    )
    assert got.outcome == "success"  # 14 + Dex 3 + Expertise 4 = 21 against 20
    assert got.player_view and got.player_view["modifier"] == 7


def test_a_milestone_leaves_a_level_to_take() -> None:
    from uro_core.rulesets.base import Award

    sheet = hero("fighter")
    for _ in range(2):
        sheet = R.progression(sheet, Award(data={"wins": 1}))
    assert "level" in {c.id for c in R.pending_choices(sheet)}
    up = R.answer_choice(sheet, "level", {"class": "fighter"})
    assert up["classes"] == {"fighter": 2} and up["uses"]["action-surge"] == 1


def test_a_spell_cast_in_the_story_costs_its_slot_and_tells_the_narrator() -> None:
    sheet = hero("wizard", 3)
    after = R.answer_choice(sheet, "cast", {"spell": "misty-step"})
    assert after["slots"]["2"] == sheet["slots"]["2"] - 1
    assert any("Misty Step" in line for line in R.sheet_lines(after))


def test_a_hero_on_its_own_burns_what_regenerates() -> None:
    spells = {"cantrips": ["fire-bolt", "ray-of-frost"], "spells": ["magic-missile"]}
    play, me, (troll,) = scene(hero("wizard", 5, **spells), "troll", apart=9, d20s=[19])
    me.sheet["slots"].update({"2": 0, "3": 0})  # so no Fireball: a cantrip or the darts
    _character(play, me, [troll])
    assert troll.flags.get("no_regen") and me.sheet["slots"]["1"] == 4
    # burned already, or nearly down, the sure thing is better again
    bolt, darts = spell("fire-bolt"), spell("magic-missile")
    assert score(play, me, troll, bolt) < score(play, me, troll, darts, 1)
    play, me, (troll,) = scene(hero("wizard", 5, **spells), "troll", apart=9)
    assert score(play, me, troll, bolt) > score(play, me, troll, darts, 1)
    troll.hp = 5
    assert score(play, me, troll, bolt) < score(play, me, troll, darts, 1)


def test_a_hero_on_its_own_counts_a_vulnerability() -> None:
    play, me, (skeleton, guard) = scene(hero("fighter"), "skeleton", "guard")
    hit = [{"op": "damage", "dice": "1d6", "type": "bludgeoning"}]
    act = spell("fire-bolt")
    assert worth(play, me, skeleton, hit, act) == 2 * worth(play, me, guard, hit, act)
