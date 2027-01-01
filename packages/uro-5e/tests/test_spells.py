"""Spells in play: what the audit of 2027-01-01 found wrong, one example each."""

from __future__ import annotations

from typing import Any

import pytest
from test_rules import hero, scene
from uro_5e import fight as fg
from uro_5e import planner
from uro_5e.bodies import from_character, spells_of
from uro_5e.compile import spell
from uro_5e.steps import legal, step


def _on(
    spell_id: str,
    class_: str,
    at: int,
    *foes: str,
    apart: int = 5,
    d20s: Any = (1,),
    **more: Any,
) -> tuple[fg.Play, fg.Body, list[fg.Body]]:
    """A caster who has just cast `spell_id` at the first foe, which failed its save."""
    key = "cantrips" if spell(spell_id).level == 0 else "spells"
    play, me, got = scene(
        hero(class_, at, **{key: [spell_id]}), *(foes or ("ogre",)), d20s=list(d20s), apart=apart
    )
    step(play, me, f"cast:{spell_id}", "foe0", more)
    return play, me, got


# --- what a spell does together ends together ------------------------------------------------


def test_hypnotic_pattern_holds_until_it_is_broken() -> None:
    play, me, (ogre,) = _on("hypnotic-pattern", "wizard", 5, apart=8)
    assert play.is_(ogre, "charmed") and play.any(ogre, ("incapacitated",))
    assert play.speed(ogre) == 0
    play.hurt(ogre, [(1, "fire")], me)
    assert not ogre.effects


def test_contagion_runs_its_course_after_three_failures() -> None:
    play, _, (ogre,) = _on("contagion", "cleric", 9, apart=1, d20s=[1, 1, 1, 1])
    assert play.is_(ogre, "poisoned")
    for _ in range(4):
        play.finish(ogre)
    assert play.is_(ogre, "poisoned")


def test_bestow_curse_is_one_curse_and_remove_curse_ends_it() -> None:
    play, me, (ogre,) = _on("bestow-curse", "cleric", 5, apart=1, choice="aim")
    kinds = {m["k"] for e in ogre.effects for m in e.mods}
    assert kinds == {"dis_against_source"} and play.is_(ogre, "cursed")
    play.apply(spell("remove-curse").always, me, ogre, spell("remove-curse"))
    assert not ogre.effects


def test_webs_hold_once_and_let_go_outside() -> None:
    play, me, (ogre,) = scene(hero("wizard", 5), "ogre", d20s=[1, 1, 1], apart=5)
    zone = play.lay(me, spell("web"), 2, ogre.pos, ogre.pos)
    for _ in range(3):
        zone.touched = []
        play.zone_hits(zone, ogre, "start")
    assert sum("restrained" in e.conditions for e in ogre.effects) == 1
    play.teleport(ogre, 60, (20, 8))
    assert not play.is_(ogre, "restrained")


def test_aid_doesnt_pile_up_and_ends() -> None:
    play, me, _ = scene(hero("cleric", 5, spells=["aid"]), "ogre", apart=9)
    most = me.max_hp
    for _ in range(3):
        play.apply(spell("aid").always, me, me, spell("aid"), level=2)
    assert me.max_hp == most + 5
    play.drop(me, next(e for e in me.effects if e.name == "Aid"), "")
    assert me.max_hp == most and me.hp <= most


# --- turns that are lost ---------------------------------------------------------------------


@pytest.mark.parametrize("name", ["command", "suggestion"])
def test_a_creature_that_must_do_something_else_doesnt_attack(name: str) -> None:
    play, me, (ogre,) = _on(name, "bard", 5, apart=2)
    play.begin(ogre)
    planner.turn(play, ogre)
    assert me.hp == me.max_hp and not play.is_(ogre, "prone")


def test_time_stop_gives_turns_in_a_row() -> None:
    play, me, (ogre,) = scene(hero("wizard", 17, spells=["time-stop"]), "ogre", apart=9)
    step(play, me, "cast:time-stop", None, {})
    play.finish(me)
    for _ in range(4):  # 1d4 + 1 with a 3
        play.advance()
        assert play.current() == "me" and me.action == 1
    play.advance()
    assert play.current() == ogre.id


def test_confusion_takes_a_players_turn_too() -> None:
    play, me, (ogre,) = scene(hero("fighter", 5), "ogre")
    play.lend(ogre, me, "Confusion", [{"k": "confused"}], {})
    play.begin(me)  # a 3 on the d10
    assert me.action == 0 and play.left(me) == 0


# --- spells that go on -----------------------------------------------------------------------


def test_a_spiritual_weapon_waits_a_turn_and_moves_20_feet() -> None:
    play, me, (near, far) = _on("spiritual-weapon", "cleric", 5, "ogre", "ogre", d20s=[15] * 4)
    far.pos = (20, 8)
    me.bonus = 1
    with pytest.raises(fg.Refused, match="on your later turns"):
        step(play, me, "again", "foe0", {})
    play.begin(me)
    with pytest.raises(fg.Refused, match="it moves 20 feet"):
        step(play, me, "again", "foe1", {})
    hp = near.hp
    step(play, me, "again", "foe0", {})
    assert near.hp < hp


def test_heat_metal_stays_on_whom_it_was_cast_on() -> None:
    play, me, _ = _on("heat-metal", "bard", 5, "ogre", "ogre")
    play.begin(me)
    with pytest.raises(fg.Refused, match="stays on whom"):
        step(play, me, "again", "foe1", {})


def test_a_hunters_mark_moves_when_its_quarry_falls() -> None:
    play, me, (one, two) = scene(hero("ranger", 5), "goblin-warrior", "ogre", apart=4)
    step(play, me, "cast:hunters-mark", "foe0", {})
    play.begin(me)
    with pytest.raises(fg.Refused, match="once whom it marks has fallen"):
        step(play, me, "again", "foe1", {})
    play.die(one)
    uses = me.use_of("free:hunters-mark"), dict(me.sheet["slots"])
    assert "again" in {a.kind for a in legal(play, me)}
    step(play, me, "again", "foe1", {})
    assert play.eff(two, "Hunter’s Mark") or play.eff(two, "Hunter's Mark")
    assert (me.use_of("free:hunters-mark"), me.sheet["slots"]) == uses


def test_conjured_animals_bite_when_they_come_near_not_as_they_appear() -> None:
    play, me, (ogre,) = scene(
        hero("druid", 5, spells=["conjure-animals"]), "ogre", d20s=[1, 1], apart=9
    )
    step(play, me, "cast:conjure-animals", "foe0", {})
    assert ogre.hp == ogre.max_hp
    play.st.zones[0].at, play.st.zones[0].cells = (5, 3), [(5, 3)]
    bonus = me.bonus
    step(play, me, "move-spell", "foe0", {"at": [5, 4]})
    assert me.bonus == bonus
    with pytest.raises(fg.Refused, match="moved it already"):
        step(play, me, "move-spell", "foe0", {"at": [5, 5]})


def test_spirit_guardians_dont_hit_again_for_a_step() -> None:
    play, me, (ogre,) = scene(hero("cleric", 5), "ogre", d20s=[1, 1, 1], apart=2)
    step(play, me, "cast:spirit-guardians", None, {})
    hp = ogre.hp
    play.zone_hits(play.st.zones[0], ogre, "end")
    after = ogre.hp
    play.begin(me)
    me.flags["disengaged"] = True
    play.walk(me, (4, 8), 30)
    assert after < hp and ogre.hp == after


def test_spikes_hurt_whoever_is_pushed_through_them() -> None:
    play, me, (ogre,) = scene(hero("druid", 5), "ogre", apart=2)
    play.lay(me, spell("spike-growth"), 2, (10, 8), (10, 8))
    play.shove(ogre, me, 10)
    assert ogre.max_hp - ogre.hp == 2 * 2 * 3


def test_a_flaming_sphere_rams_whom_it_rolls_onto() -> None:
    play, me, (ogre, other) = scene(hero("druid", 5), "ogre", "ogre", d20s=[1, 1], apart=3)
    other.pos = (8, 10)
    zone = play.lay(me, spell("flaming-sphere"), 2, (7, 8), (7, 8))
    play.move_zone(zone, (8, 8))
    assert ogre.hp < ogre.max_hp and other.hp == other.max_hp


# --- numbers ---------------------------------------------------------------------------------


def test_agonizing_blast_adds_charisma_to_every_beam() -> None:
    sheet = hero("warlock", 5)
    sheet["invocations"] = ["agonizing-blast"]
    play, me, (giant,) = scene(sheet, "hill-giant", d20s=[19, 19], apart=9)
    step(play, me, "cast:eldritch-blast", "foe0", {})
    assert giant.max_hp - giant.hp == 2 * (3 + me.mod("cha"))


def test_an_evokers_bonus_is_on_the_one_roll_everyone_shares() -> None:
    play, me, (a, b) = scene(hero("wizard", 10), "hill-giant", "hill-giant", d20s=[1, 1], apart=9)
    b.pos = (14, 11)
    step(play, me, "cast:fireball", "foe0", {"level": 3})
    assert a.max_hp - a.hp == b.max_hp - b.hp == 24 + me.mod("int")


def test_ice_knife_grows_its_cold_and_not_its_edge() -> None:
    _, _, (ogre,) = _on("ice-knife", "wizard", 5, d20s=[19, 1], level=3)
    assert ogre.max_hp - ogre.hp == 3 + 4 * 3  # 1d10, and 2d6 + 2d6


def test_chromatic_orb_leaps_on_a_double_once_to_each() -> None:
    _, _, foes = _on("chromatic-orb", "sorcerer", 5, "ogre", "ogre", "ogre", d20s=[19] * 9, level=1)
    assert [f.hp < f.max_hp for f in foes] == [True, True, False]  # every die shows a 3


def test_sleep_passes_over_what_never_tires() -> None:
    play, _, (zombie,) = _on("sleep", "wizard", 1, "zombie")
    assert not play.any(zombie, ("incapacitated", "unconscious"))


def test_prismatic_spray_halves_on_a_save() -> None:
    _, _, (giant,) = _on("prismatic-spray", "wizard", 13, "hill-giant", d20s=[20], apart=3)
    assert giant.max_hp - giant.hp == 12 * 3 // 2


# --- answers ---------------------------------------------------------------------------------


def test_shield_stops_magic_missile() -> None:
    play, me, _ = scene(hero("wizard", 5), "ogre", apart=5)
    play.st.bodies["mage"] = mage = from_character(hero("wizard", 5), "mage", "theirs")
    mage.is_pc, mage.pos = True, (12, 8)
    step(play, me, "cast:magic-missile", "mage", {})
    assert mage.hp == mage.max_hp and not mage.reaction


def test_a_countered_slot_is_kept_and_a_subtle_spell_isnt_countered() -> None:
    def duel(**more: Any) -> tuple[fg.Play, fg.Body, fg.Body]:
        sheet = hero("sorcerer", 5, spells=["fireball"], metamagic=["subtle", "quickened"])
        play, me, _ = scene(sheet, "ogre", d20s=[1, 1], apart=8)
        mage = from_character(hero("wizard", 5, spells=["counterspell"]), "mage", "theirs")
        mage.pos, play.st.bodies["mage"] = (12, 12), mage
        step(play, me, "cast:fireball", "foe0", more)
        return play, me, play.b("foe0")

    _, me, ogre = duel()
    assert ogre.hp == ogre.max_hp and me.sheet["slots"]["3"] == 2
    _, me, ogre = duel(metamagic=["subtle"])
    assert ogre.hp < ogre.max_hp and me.sheet["slots"]["3"] == 1


def test_sanctuary_turns_a_spell_aside() -> None:
    play, me, (ogre,) = scene(hero("wizard", 5), "ogre", d20s=[1], apart=5)
    play.lend(ogre, ogre, "Sanctuary", [{"k": "sanctuary", "dc": 15}], {})
    step(play, me, "cast:magic-missile", "foe0", {})
    assert ogre.hp == ogre.max_hp


def test_a_death_ward_holds_against_a_word_that_kills() -> None:
    play, _, (ogre,) = scene(hero("wizard", 17), "ogre")
    play.lend(ogre, ogre, "Death Ward", [{"k": "death_ward"}], {})
    play.slay(ogre)
    assert ogre.up
    play.slay(ogre)
    assert ogre.dead


def test_a_spell_that_takes_no_hold_isnt_concentrated_on() -> None:
    play, me, _ = scene(hero("cleric", 3, spells=["hold-person"]), "guard", d20s=[20], apart=5)
    step(play, me, "cast:hold-person", "foe0", {})
    assert not me.conc


def test_an_unseen_foe_cant_be_held() -> None:
    play, me, (guard,) = scene(hero("cleric", 3, spells=["hold-person"]), "guard", apart=5)
    play.afflict(guard, "invisible", guard, {})
    with pytest.raises(fg.Refused, match="can't see"):
        step(play, me, "cast:hold-person", "foe0", {})


# --- choices ---------------------------------------------------------------------------------


def test_the_caster_chooses_what_a_spell_leaves_open() -> None:
    play, me, _ = scene(hero("cleric", 5, spells=["protection-from-energy"]), "ogre", apart=9)
    step(play, me, "cast:protection-from-energy", "me", {"choice": "cold"})
    assert play.hurt(me, [(10, "cold")], None) == 5
    play, me, _ = scene(hero("wizard", 7, spells=["fire-shield"]), "ogre", apart=9)
    step(play, me, "cast:fire-shield", "me", {"choice": "chill"})
    assert play.hurt(me, [(10, "fire")], None) == 5


def test_enlarge_a_friend_reduce_a_foe() -> None:
    sheet = hero("wizard", 3, spells=["enlarge-reduce"])
    play, me, (ogre,) = scene(sheet, "ogre", d20s=[1], apart=5)
    step(play, me, "cast:enlarge-reduce", "foe0", {})
    assert play.size(ogre) == 1
    play, me, _ = scene(sheet, "ogre", d20s=[1], apart=5)
    step(play, me, "cast:enlarge-reduce", "me", {})
    assert play.size(me) == 2


def test_shapechange_keeps_the_mind_and_the_spells() -> None:
    play, me, _ = scene(hero("druid", 17, spells=["shapechange"]), "ogre", apart=9)
    wis = me.abilities["wis"]
    step(play, me, "cast:shapechange", None, {"form": "adult-white-dragon"})
    assert me.monster == "adult-white-dragon" and me.abilities["wis"] == wis
    play.begin(me)
    assert any(play.slot_for(me, sid, 1) for sid in spells_of(me) if spell(sid).level == 1)


def test_goodberries_are_eaten_one_at_a_time() -> None:
    play, me, _ = scene(hero("druid", 1, spells=["goodberry"]), "ogre", apart=9)
    step(play, me, "cast:goodberry", None, {})
    me.hp = 3
    step(play, me, "item:goodberry", "me", {})
    assert me.hp == 4 and me.sheet["pack"]["goodberry"] == 9


def test_haste_gives_a_dash_or_an_attack() -> None:
    play, me, _ = scene(hero("fighter", 5), "ogre", d20s=[2] * 5)
    me.flags["haste"] = True
    step(play, me, "attack", "foe0", {})
    step(play, me, "dash", None, {})
    with pytest.raises(fg.Refused):
        step(play, me, "dash", None, {})


def test_everything_still_ends_when_the_caster_falls() -> None:
    play, me, (ogre,) = _on("irresistible-dance", "wizard", 11)
    assert play.is_(ogre, "charmed") and play.speed(ogre) == 0
    play.hurt(me, [(me.hp, "fire")], None)
    assert not ogre.effects
