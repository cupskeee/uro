"""What the review of 2027-01-01 found, one case each: every one of these was once wrong."""

from __future__ import annotations

import json
import re
import subprocess
import sys
from typing import Any

import pytest
from test_rules import Loaded, R, hero, scene
from uro_5e import Fifth, planner
from uro_5e import character as ch
from uro_5e import fight as fg
from uro_5e.bodies import from_character, from_monster
from uro_5e.compile import monster as stat_of
from uro_5e.items import item
from uro_5e.steps import USES, legal, step, uses_now
from uro_core.rulesets.base import Action, CharSpec, CharSpecError, CheckRequest, Combatant
from uro_core.rulesets.rng import Rng

ROUND = {"kind": "rounds", "rounds": 10}


def act_of(monster: str, name: str) -> Any:
    stat = stat_of(monster)
    every = (*stat.actions, *stat.bonus, *stat.reactions, *stat.legendary)
    return next(a for a in every if a.name == name)


def stored(sheet: dict[str, Any]) -> dict[str, Any]:
    """A sheet as Postgres gives it back: JSONB keeps its keys by length, then by letter."""

    def go(x: Any) -> Any:
        if isinstance(x, dict):
            return {k: go(x[k]) for k in sorted(x, key=lambda k: (len(k), k))}
        return [go(v) for v in x] if isinstance(x, list) else x

    out: dict[str, Any] = go(json.loads(json.dumps(sheet)))
    return out


def level(sheet: dict[str, Any], **answer: Any) -> dict[str, Any]:
    return R.answer_choice({**sheet, "levels_ready": 1}, "level", answer)


def friend(play: fg.Play, name: str, at: tuple[int, int], id_: str = "pal") -> Any:
    b = from_monster(name, id_, id_, "ours")
    b.pos = at
    play.st.bodies[id_] = b
    play.st.order.append(id_)
    return b


# --- a turn's economy ------------------------------------------------------------------------


def test_the_action_of_a_surge_is_never_a_magic_one() -> None:
    sheet = hero("cleric", 5, multiclass={"fighter": 2}, abilities={"str": 14, "wis": 15})
    play, me, _ = scene(sheet, "ogre")
    step(play, me, "use:turn-undead", None, {})
    step(play, me, "use:action-surge", None, {})
    assert "turn-undead" not in uses_now(play, me)
    with pytest.raises(fg.Refused):
        step(play, me, "use:turn-undead", None, {})
    step(play, me, "attack", "foe0", {})


def test_a_rage_casts_nothing_from_a_wand_either() -> None:
    sheet = hero("barbarian", 5, items=["wand-of-fireballs"])
    sheet["attuned"] = ["wand-of-fireballs"]
    play, me, _ = scene(sheet, "ogre", apart=6)
    step(play, me, "use:rage", None, {})
    with pytest.raises(fg.Refused, match="can't cast"):
        step(play, me, "item:wand-of-fireballs", "foe0", {})
    assert "item:wand-of-fireballs" not in {a.kind for a in legal(play, me)}


def test_a_crossbow_fires_once_for_each_action_it_is_given() -> None:
    sheet = hero("fighter", 5, weapons=["heavy-crossbow"])
    play, me, _ = scene(sheet, "ogre", apart=6)
    step(play, me, "attack", "foe0", {})
    with pytest.raises(fg.Refused, match="takes time to load"):
        step(play, me, "attack", "foe0", {})
    step(play, me, "use:action-surge", None, {})
    step(play, me, "attack", "foe0", {})
    assert len([line for line in play.log if "Heavy Crossbow at" in line]) == 2


def test_the_charmed_strike_their_charmer_in_no_way() -> None:
    for kind in ("attack", "use:flurry", "use:martial-arts", "grapple"):
        play, me, _ = scene(hero("monk", 5), "ogre")
        play.afflict(me, "charmed", play.b("foe0"), ROUND)
        with pytest.raises(fg.Refused, match="Charmed"):
            step(play, me, kind, "foe0", {})


def test_no_one_reaches_the_banished_or_the_dead() -> None:
    play, me, (foe, other) = scene(hero("paladin", 5), "ogre", "ogre")
    play.afflict(foe, "banished", me, ROUND)
    with pytest.raises(fg.Refused, match="beyond that"):
        step(play, me, "attack", "foe0", {})
    play.die(other)
    with pytest.raises(fg.Refused, match="beyond that"):
        step(play, me, "use:lay-on-hands", "foe1", {})
    assert me.use_of("lay-on-hands") == 25


def test_the_dazed_do_one_thing() -> None:
    for first, then in (("move", "attack"), ("attack", "move")):
        play, me, (foe,) = scene(hero("fighter", 5), "ogre")
        play.lend(foe, me, "Dazed", [{"k": "one_thing"}], ROUND)
        step(play, me, first, "foe0" if first == "attack" else None,
             {"to": [5, 9]} if first == "move" else {})  # fmt: skip
        with pytest.raises(fg.Refused):
            step(play, me, then, "foe0" if then == "attack" else None,
                 {"to": [4, 9]} if then == "move" else {})  # fmt: skip


def test_a_fireball_stops_at_a_wall() -> None:
    play, me, (foe,) = scene(hero("wizard", 5, spells=["fireball"]), "ogre", apart=8)
    play.st.walls = [(9, y) for y in range(16)]
    step(play, me, "cast:fireball", None, {"at": [13, 8]})
    assert foe.hp == foe.max_hp and any("stops at the wall" in x for x in play.log)


def test_hastes_action_is_offered_as_all_it_can_be() -> None:
    play, me, _ = scene(hero("fighter", 5), "ogre")
    me.action, me.flags["haste"] = 0, True
    assert {"attack", "dash", "disengage", "hide"} <= {a.kind for a in legal(play, me)}
    druid, me, (_foe,) = scene(hero("druid", 5), "ogre")
    druid.become(me, "wolf", keep_mind=True)
    me.action, me.flags["haste"] = 0, True
    step(druid, me, "attack", "foe0", {})
    assert "haste" not in me.flags


def test_what_cannot_be_done_is_refused_not_paid_for() -> None:
    play, me, _ = scene(hero("paladin", 5, weapons=["longbow"]), "ogre", apart=6)
    with pytest.raises(fg.Refused, match="melee weapon"):
        step(play, me, "attack", "foe0", {"smite": "divine-smite"})
    sheet = hero("sorcerer", 5, spells=["fireball"], metamagic=["twinned"])
    play, me, _ = scene(sheet, "ogre", apart=6)
    with pytest.raises(fg.Refused, match="can't be Twinned"):
        step(play, me, "cast:fireball", "foe0", {"metamagic": ["twinned"]})


def test_a_foe_in_hiding_is_not_given_away() -> None:
    play, me, (foe,) = scene(hero("fighter"), "spy", apart=3)
    foe.flags["hidden"] = 18
    acts = {a.kind: a.targets for a in legal(play, me)}
    assert "attack" not in acts and "search" in acts
    step(play, me, "move", None, {})
    assert me.pos == (5, 8)
    with pytest.raises(fg.Refused, match="in hiding"):
        step(play, me, "attack", "foe0", {})


# --- whole turns -----------------------------------------------------------------------------


def turn(play: fg.Play, **data: Any) -> tuple[fg.Fight, list[Any]]:
    action = Action(kind="turn", actor_id="me", data=data)
    st, effects = R.resolve_action(play.st, action, play.rng)
    assert isinstance(st, fg.Fight)
    return st, effects


def test_a_turn_refuses_what_it_does_not_read() -> None:
    play, _, _ = scene(hero("fighter"), "ogre")
    for data, words in (
        ({"step": [{"kind": "end"}]}, "not 'step'"),
        ({"steps": [{"kind": "attack", "target": "foe0"}]}, "not 'target'"),
        ({"steps": [{"kind": "attack"}, {"kind": "cast:wish"}]}, "step 2"),
        ({"steps": [{"kind": "attack"}, {"kind": "sing"}]}, "step 2"),
    ):
        with pytest.raises(fg.Refused, match=words):
            turn(play, **data)


def test_a_turn_whose_dice_have_fallen_stands() -> None:
    """Refused, it would have said how they fell, and the same dice would fall again."""
    play, _, _ = scene(hero("fighter"), "ogre", d20s=[10, 20, 20, 20])
    steps = [{"kind": "grapple", "target_id": "foe0"}, {"kind": "release", "target_id": "foe0"}]
    st, _ = turn(play, steps=steps)
    assert any("can't release any more" in line for line in st.last)
    play, _, _ = scene(hero("fighter"), "ogre")
    with pytest.raises(fg.Refused, match="no hold on them"):
        turn(play, steps=steps[1:])


def test_one_action_sent_alone_leaves_the_rest_of_the_turn() -> None:
    sheet = hero("fighter")
    sheet["pack"], sheet["uses"]["second-wind"] = {}, 0
    play, _me, _ = scene(sheet, "ogre")
    st, _ = R.resolve_action(
        play.st, Action(kind="attack", actor_id="me", target_id="foe0"), play.rng
    )
    assert R.current_actor(st) == "me" and "move" in {a.kind for a in R.legal_actions(st, "me")}


def test_a_save_on_a_foes_turn_is_not_shown_as_ones_own_choice() -> None:
    play, _me, _ = scene(hero("wizard"), "ghoul")
    play.st.turn = 1
    play.begin(play.b("foe0"))
    action = Action(kind="turn", actor_id="foe0", data={"auto": True})
    for seed in range(6):
        _, effects = R.resolve_action(play.st, action, Rng(seed))
        assert all(not e.viewer for e in effects)


# --- rolls as they are shown -----------------------------------------------------------------


@pytest.mark.parametrize("seed", range(40))
def test_the_numbers_shown_give_the_result(seed: int) -> None:
    sheet = hero(ch.CLASSES[seed % 12], 1 + seed % 20)
    sheet["inspiration"] = True
    play, me, (_foe,) = scene(sheet, "ogre")
    play.rng = fg.Dice(Rng(seed))
    me.flags["inspired"] = "d8"
    play.save(me, "dex", 15)
    play.check(me, "athletics", 15)
    step(play, me, "attack", "foe0", {})
    for r in play.rolls["me"]:
        extra = sum(p["step"] for p in r.get("parts", []))
        assert r["total"] == r.get("kept", r["dice"][0]) + r["modifier"] + extra
        assert len(r["dice"]) == 1 or (r["kept"] in r["dice"] and r["with"])
        if r["band"] in ("success", "failure"):
            assert (r["total"] >= r["against"]) == (r["band"] == "success")


def test_a_20_rolled_again_is_a_critical_hit() -> None:
    sheet = hero("fighter")
    sheet["inspiration"] = True
    play, me, _ = scene(sheet, "ogre", d20s=[4, 20])
    step(play, me, "attack", "foe0", {})
    assert play.rolls["me"][0]["band"] == "critical hit"


def test_a_stunned_dragon_still_shrugs_it_off() -> None:
    play, me, (foe,) = scene(hero("wizard"), "adult-red-dragon")
    play.afflict(foe, "stunned", me, ROUND)
    assert play.save(foe, "dex", 15) and foe.use_of("legendary-resistance") == 2


# --- the fight -------------------------------------------------------------------------------


def test_an_image_struck_gives_the_unseen_away() -> None:
    play, me, (foe,) = scene(hero("fighter"), "ogre", d20s=[15, 15], other=6)
    play.afflict(me, "invisible", me, ROUND, on_act=True)
    play.lend(foe, foe, "Mirror Image", [{"k": "images", "v": 3}], ROUND)
    step(play, me, "attack", "foe0", {})
    assert any("strikes an image" in x for x in play.log) and not play.is_(me, "invisible")


def test_mercy_is_for_whom_it_was_meant() -> None:
    play, me, (foe,) = scene(hero("fighter"), "ogre", d20s=[15], other=6)
    me.hp = 1
    foe.passive.append({"k": "thorns", "dice": "2d6", "type": "fire"})
    step(play, me, "attack", "foe0", {"nonlethal": True})
    assert me.hp == 0 and not me.out


def test_ice_knife_bursts_on_whoever_threw_it() -> None:
    play, me, _ = scene(hero("druid", 3, spells=["ice-knife"]), "ogre", d20s=[15, 15, 1, 1])
    step(play, me, "cast:ice-knife", "foe0", {})
    assert me.hp < me.max_hp


def test_brutal_strikes_are_the_ones_asked_for() -> None:
    def struck(level_: int, effect: Any) -> tuple[fg.Play, Any]:
        sheet = hero("barbarian", level_)
        play, me, (foe,) = scene(sheet, "ogre", d20s=[15, 15])
        step(play, me, "attack", "foe0", {"reckless": True, "brutal": effect, "once": True})
        return play, foe

    play, foe = struck(13, "staggering")
    assert foe.pos == (6, 8) and play.eff(foe, "Staggered")
    play, foe = struck(13, "sundering")
    assert play.eff(foe, "Sundered")
    play, foe = struck(17, ["hamstring", "sundering"])
    assert play.eff(foe, "Hamstrung") and play.eff(foe, "Sundered")
    for level_, effect in ((9, "staggering"), (13, ["hamstring", "forceful"]), (9, "xyzzy")):
        with pytest.raises(fg.Refused):
            struck(level_, effect)


def test_a_thrown_javelin_is_a_melee_weapon() -> None:
    play, me, _ = scene(hero("paladin", 11, weapons=["javelin"]), "ogre", d20s=[15], apart=7)
    me.dash = -me.speeds["walk"]  # it stays where it is, and throws
    step(play, me, "attack", "foe0", {"smite": "divine-smite", "once": True})
    assert any("casts Divine Smite" in x for x in play.log)
    assert any("radiant" in x for x in play.log)


def test_the_same_dice_fall_whatever_memory_holds() -> None:
    """Five Hellish Rebukes inside one Fireball: each has its own dice, every time."""
    logs = set()
    for junk in range(6):
        keep = [{"n": i} for i in range(junk * 37)]
        st = fg.Fight(encounter_id="t")
        mage = from_monster("mage", "mage", "mage", "theirs")
        mage.pos = (15, 8)
        st.bodies["mage"] = mage
        for i in range(5):
            b = from_character(
                hero("warlock", 9, species="tiefling", lineage="infernal"), f"p{i}", "ours"
            )
            b.is_pc, b.pos = True, (4, 6 + i)
            st.bodies[b.id] = b
        st.order = list(st.bodies)
        play = fg.Play(st, Rng(7))
        play.cast(play.b("mage"), "fireball", [], level=3, at=(4, 8), free=True)
        logs.add("\n".join(play.log))
        del keep
    assert len(logs) == 1


def test_nothing_hangs_on_the_order_of_a_set() -> None:
    code = (
        "from uro_5e import fight as fg, character as ch\n"
        "import sys; sys.path.insert(0, 'packages/uro-5e/tests'); sys.path.insert(0, 'tests')\n"
        "from test_rules import hero, scene\n"
        "play, me, (foe,) = scene(hero('monk', 13), 'ogre', d20s=[1])\n"
        "me.flags['hit_by'] = 'foe0'\n"
        "play.hurt(me, [(2, 'piercing'), (1, 'fire'), (1, 'cold')], foe)\n"
        "print(play.log)\n"
    )
    out = {
        subprocess.run(
            [sys.executable, "-c", code], env={"PYTHONHASHSEED": str(seed)},
            capture_output=True, text=True, check=True,
        ).stdout
        for seed in range(1, 6)
    }  # fmt: skip
    assert len(out) == 1 and "piercing (deflected)" in out.pop()


def test_the_dying_burn_where_they_lie() -> None:
    play, me, _ = scene(hero("fighter"), "ogre")
    play.lend(play.b("foe0"), me, "Fire", [
        {"k": "tick", "dice": "1d6", "type": "fire", "edge": "start"}], ROUND)  # fmt: skip
    me.hp = 0
    play.begin(me)
    assert me.deaths[1] == 1


def test_held_at_the_brink_a_caster_may_still_lose_the_spell() -> None:
    sheet = hero("wizard", 5, species="orc", spells=["haste"])
    play, me, (foe,) = scene(sheet, "ogre", d20s=[1])
    step(play, me, "cast:haste", "me", {})
    play.hurt(me, [(me.hp + 1, "fire")], foe)
    assert me.hp == 1 and not me.conc


def test_a_rage_ends_with_whoever_falls() -> None:
    play, me, (foe,) = scene(hero("barbarian", 15), "ogre", d20s=[1, 1])
    step(play, me, "use:rage", None, {})
    me.flags["relentless"] = 9
    play.hurt(me, [(me.hp + 1, "fire")], foe)
    assert me.hp == 0 and not play.raging(me)


def test_a_wild_shape_ends_with_the_will_to_hold_it() -> None:
    play, me, (foe,) = scene(hero("druid", 5), "ogre")
    step(play, me, "use:wild-shape", None, {})
    play.afflict(me, "stunned", foe, ROUND)
    assert not me.form


def test_hastes_end_leaves_one_standing_still() -> None:
    play, me, _ = scene(hero("wizard", 5, spells=["haste"]), "ogre")
    step(play, me, "cast:haste", "me", {})
    play.break_conc(me)
    assert play.speed(me) == 0


@pytest.mark.parametrize(
    ("monster", "attack", "kind"),
    [("vampire", "Bite", "necrotic"), ("clay-golem", "Slam", "acid")],
)
def test_a_drain_takes_only_what_it_names(monster: str, attack: str, kind: str) -> None:
    play, me, (foe,) = scene(hero("cleric", 11), monster, d20s=[1 if monster == "vampire" else 15])
    most, foe.hp = me.max_hp, 10
    play.perform(foe, act_of(monster, attack), ["me"])
    said = " ".join(play.log)
    named = int(re.search(rf"(\d+) {kind}", said)[1])  # type: ignore[index]
    assert most - me.max_hp == named
    if monster == "vampire":
        assert foe.hp == 10 + named


def test_a_kiss_that_drains_lowers_the_maximum() -> None:
    play, me, (foe,) = scene(hero("fighter", 9), "succubus", d20s=[1])
    most = me.max_hp
    play.perform(foe, act_of("succubus", "Draining Kiss"), ["me"])
    assert me.max_hp == most - (most - me.hp) < most


def test_aid_ends_being_stable_with_being_down() -> None:
    play, me, (_foe,) = scene(hero("fighter"), "ogre")
    me.hp, me.stable = 0, True
    play.cast(me, "aid", ["me"], level=2, free=True)
    assert me.hp == 5 and not me.stable


@pytest.mark.parametrize(
    ("monster", "name"),
    [("weretiger", "Prowl"), ("tarrasque", "World-Shaking Movement")],
)
def test_moving_is_not_striking(monster: str, name: str) -> None:
    acts = act_of(monster, name).ops()
    assert all("attack" not in o for o in acts if o["op"] == "do" and "times" not in o)


def test_the_swallowed_are_out_of_reach() -> None:
    play, me, (toad, guard) = scene(hero("fighter"), "giant-toad", "guard")
    play.op_swallow({}, toad, me, act_of("giant-toad", "Swallow"), 0, 0, None, 0)
    assert play.cover(guard, me) == 99 and me not in play.foes(guard)
    assert play.foes(me) == [toad] and me in play.foes(toad)


def test_a_pull_ends_beside_whoever_pulls() -> None:
    play, me, (foe,) = scene(hero("fighter"), "guard")
    for at in ((11, 10), (10, 9), (12, 3)):
        foe.pos = at
        play.shove(foe, me, -60)
        assert play.gap(me, foe) == 5
    foe.pos = (7, 9)
    play.shove(foe, me, 20)
    assert foe.pos == (11, 11)  # twice as far across as down, as it stood


def _cloud(play: fg.Play, foe: Any) -> None:
    play.cast(foe, "cloudkill", [], level=5, at=(12, 8), free=True)
    play.log.clear()


def test_however_one_comes_into_a_cloud_it_hurts() -> None:
    sheet = hero("fighter", 11)
    play, me, (foe,) = scene(sheet, "ogre", apart=18)
    _cloud(play, foe)
    play.teleport(me, 60, (12, 8))
    assert me.hp < me.max_hp
    play, me, (foe, held) = scene(sheet, "ogre", "guard", apart=18)
    me.pos, held.pos = (13, 14), (12, 14)
    play.st.zones = []
    play.cast(foe, "moonbeam", [], level=2, at=(12, 9), free=True)
    play.afflict(held, "grappled", me, {}, escape={"dc": 12, "skill": "athletics"})
    play.st.zones[0].who = "any"
    play.walk(me, (13, 9), 60)
    assert held.hp < held.max_hp


def test_an_area_is_rolled_once_even_when_a_death_goes_off_in_it() -> None:
    st = fg.Fight(encounter_id="t")
    me = from_character(hero("wizard", 5), "me", "ours")
    me.pos = (5, 8)
    st.bodies["me"] = me
    for i, name in enumerate(("dust-mephit", "hill-giant", "hill-giant", "hill-giant")):
        b = from_monster(name, f"f{i}", f"f{i}", "theirs")
        b.pos, b.saves = (12 + 3 * (i % 2), 6 + 3 * (i // 2)), dict.fromkeys(ch.ABILITIES, -20)
        st.bodies[b.id] = b
    st.order = list(st.bodies)
    for spell_id in ("fireball", "cloudkill"):
        play = fg.Play(st, Rng(3))
        play.cast(play.b("me"), spell_id, [], level=5, at=(14, 8), free=True)
        lost = {play.b(f"f{i}").max_hp - play.b(f"f{i}").hp for i in (1, 2, 3)}
        assert len(lost) == 1 and lost != {0}, spell_id


def test_reactions_keep_to_their_rules() -> None:
    play, me, (foe,) = scene(hero("fighter"), "guard")
    play.afflict(foe, "charmed", me, ROUND)
    play.walk(me, (1, 8), 30)
    assert not any("strikes as" in x for x in play.log)
    play, me, (foe,) = scene(hero("fighter"), "guard")
    play.basic(foe, "disengage")
    play.finish(foe)
    play.run_from(foe, me, 30)
    assert any("me strikes as foe0 moves away" in x for x in play.log)


def test_innate_sorcery_is_for_a_sorcerers_spells() -> None:
    sheet = hero("cleric", 5, multiclass={"sorcerer": 1}, abilities={"cha": 14, "wis": 15},
                 cantrips=["sacred-flame"])  # fmt: skip
    play, me, _ = scene(sheet, "ogre", d20s=[10, 10, 10], apart=4)
    before = fg.spell_numbers(me, "sacred-flame")[0]
    own = sheet["known"]["sorcerer"]["cantrips"][0]
    mine = fg.spell_numbers(me, own)[0]
    step(play, me, "use:innate-sorcery", None, {})
    assert fg.spell_numbers(me, "sacred-flame")[0] == before
    assert fg.spell_numbers(me, own)[0] == mine + 1


# --- characters ------------------------------------------------------------------------------


def test_a_sheet_outlives_the_database() -> None:
    """Which class came first was kept in the order of an object's keys."""
    for own, more in (
        ("paladin", {"multiclass": {"bard": 1}, "abilities": {"str": 15, "cha": 14}}),
        ("fighter", {"multiclass": {"wizard": 3}, "abilities": {"str": 15, "int": 14}}),
    ):
        sheet = hero(own, 5, **more)
        back = stored(sheet)
        a, b = from_character(sheet, "x", "t"), from_character(back, "x", "t")
        assert a.saves == b.saves and a.ac == b.ac and a.passive == b.passive
        assert ch.max_hp(back) == sheet["max_hp"]
        assert stored(level(sheet, **{"class": own})) == stored(level(back, **{"class": own}))


@pytest.mark.parametrize(
    ("own", "options"),
    [("wizard", {"divine-order": "protector"}), ("wizard", {"nonsense": "x"}),
     ("warlock", {"fiendish-resilience": "force"}), ("cleric", {"blessed-strikes": "potent"}),
     ("bard", {"magical-discoveries": "wish"}), ("sage", {})][:5],
)  # fmt: skip
def test_an_option_is_one_the_character_has(own: str, options: dict[str, str]) -> None:
    with pytest.raises(CharSpecError):
        hero(own, 6, options=options)


def test_low_level_choices_do_something() -> None:
    plain, wise = hero("cleric"), hero("cleric", options={"divine-order": "thaumaturge"})
    assert len(wise["cantrips"]) == len(plain["cantrips"]) + 1
    a, b = from_character(plain, "x", "t"), from_character(wise, "x", "t")
    assert b.skills["religion"] == a.skills["religion"] + 3
    warlock = hero("warlock", 5, invocations=["fiendish-vigor", "eldritch-spear"])
    play, me, _ = scene(warlock, "ogre", apart=18)
    warlock = me.sheet
    warlock["pact"] = 0
    assert play.slot_for(me, "false-life", 1) == 1
    assert play.farther(me, fg.spell("eldritch-blast")) == 150


def test_free_castings_are_free() -> None:
    gnome = hero("fighter", species="gnome", lineage="forest-gnome")
    assert gnome["uses"]["free:speak-with-animals"] == 2
    play, me, _ = scene(hero("druid", 6, options={"land": "arid"}), "ogre", apart=6)
    me.sheet["slots"] = dict.fromkeys(me.sheet["slots"], 0)
    step(play, me, "cast:fireball", "foe0", {})
    assert play.slot_for(me, "fireball", 3) is None
    assert "prestidigitation" in ch.castable(hero("fighter", species="gnome", lineage="rock-gnome"))


def test_a_new_pick_joins_the_old_ones() -> None:
    chosen = ["detect-magic", "feather-fall", "identify", "fog-cloud", "sleep", "blur", "web"]
    sheet = hero("wizard", 4, spells=chosen)
    got = level(sheet, spells=["fireball"])
    assert {"fireball", *chosen} <= set(got["prepared"])


def test_a_level_heeds_what_it_is_told() -> None:
    sheet = hero("fighter", 3, style="archery")
    got = level(sheet, raises=["con", "con"], style="defense")
    assert got["abilities"]["con"] == sheet["abilities"]["con"] + 2 and got["style"] == ["defense"]
    with pytest.raises(CharSpecError):
        level(got, raises=["con"])
    bard = hero("bard", 2)
    new = [s for s in reversed(ch.SKILLS) if s not in bard["skills"]][:3]
    assert set(new) <= set(level(bard, skills=new)["skills"])
    with pytest.raises(CharSpecError, match="doesn't give you that"):
        level(hero("fighter", 1), skills=["medicine"])
    rogue = level(hero("fighter", 4, abilities={"str": 15, "dex": 14}), **{"class": "rogue"})
    gained = set(rogue["skills"]) - set(hero("fighter", 4)["skills"])
    assert gained and gained <= set(ch.class_skills("rogue")[1])
    assert "eyebite" in level(hero("warlock", 10), arcana=["eyebite"])["arcana"]


def test_magic_initiate_takes_another_list_each_time() -> None:
    sheet = hero("wizard", background="sage", origin_feat="magic-initiate",
                 options={"magic-initiate": "druid, shillelagh, guidance, goodberry"})  # fmt: skip
    assert sheet["initiate_lists"] == ["wizard", "druid"]
    assert {"shillelagh", "guidance", "goodberry"} <= set(sheet["initiate"])
    with pytest.raises(CharSpecError):
        hero("wizard", background="sage", origin_feat="magic-initiate",
             options={"magic-initiate": "wizard"})  # fmt: skip


def test_a_boon_raises_past_twenty_and_strikes_on_a_twenty() -> None:
    spec = {"feats": ["boon-of-irresistible-offense"]}
    sheet = hero("fighter", 19, **spec)
    assert sheet["abilities"]["str"] == 21
    play, me, (_foe,) = scene(sheet, "hill-giant", d20s=[20])
    step(play, me, "attack", "foe0", {"once": True})
    assert any("Overwhelming Strike +21" in x for x in play.log)


def test_a_drained_maximum_holds_through_a_short_rest() -> None:
    sheet = {**hero("fighter", 5), "max_lost": 20, "hp": 10}
    got = R.answer_choice(sheet, "rest", {"rest": "short"})
    assert got["hp"] <= got["max_hp"] - 20
    assert "max_lost" not in R.answer_choice(sheet, "rest", {"rest": "long"})


def test_spells_are_prepared_when_the_rules_say() -> None:
    def other(sheet: dict[str, Any], n: int) -> list[str]:
        name = next(iter(sheet["classes"]))
        now, top = sheet["prepared"], ch.known_spells(name, 5)[2]
        new = [s for s, lv in ch.spell_list(name, 5).items() if 0 < lv <= top and s not in now]
        return [*now[n:], *new[:n]]

    for own, by_night, by_level in (("wizard", 5, 0), ("paladin", 1, 0), ("bard", 0, 1)):
        fought = {**hero(own, 5), "study": {}}
        with pytest.raises(CharSpecError, match="after a"):
            R.answer_choice(fought, f"prepare-{own}", {"spells": other(fought, 1)})
        rested = R.answer_choice(fought, "rest", {"rest": "long"})
        if by_night:
            R.answer_choice(rested, f"prepare-{own}", {"spells": other(rested, by_night)})
        if by_night < 5:
            with pytest.raises(CharSpecError):
                R.answer_choice(rested, f"prepare-{own}", {"spells": other(rested, by_night + 1)})
        assert level(fought)["study"].get(own, 0) == by_level


def test_choices_offered_are_choices_taken() -> None:
    druid = hero("druid", 5)
    rest = next(c for c in R.pending_choices(druid) if c.id == "rest")
    for option in rest.options:
        R.answer_choice(druid, "rest", {k: v for k, v in option.items() if k != "hit_dice"})
    assert not any("land" in o for c in R.pending_choices(hero("druid", 2)) for o in c.options)
    with pytest.raises(CharSpecError, match="at most 5"):
        low = Fifth({"max_level": 5})
        commoner = low.new_character(CharSpec(data={}), Rng(0))
        low.answer_choice(commoner, "class", {"class": "wizard", "level": 20})


def test_armour_is_worn_by_who_has_it() -> None:
    sheet = hero("fighter")
    for armor in ("plate-armor", "shield"):
        with pytest.raises(CharSpecError):
            R.answer_choice(sheet, "equipment", {"armor": armor})
    off = R.answer_choice(sheet, "equipment", {"armor": ""})
    assert R.answer_choice(off, "equipment", {"armor": "chain-mail"})["armor"] == "chain-mail"
    with pytest.raises(CharSpecError):
        Fifth({"add_items": False}).answer_choice(sheet, "equipment", {"add": "staff-of-power"})


def test_a_slot_buys_back_what_it_may() -> None:
    play, me, _ = scene(hero("bard", 5), "ogre")
    me.sheet["uses"]["bardic-inspiration"] = 0
    step(play, me, "use:font-of-inspiration", None, {})
    assert me.use_of("bardic-inspiration") == 1
    play, me, _ = scene(hero("druid", 5), "ogre")
    me.sheet["uses"]["wild-shape"] = 0
    step(play, me, "use:wild-resurgence", None, {})
    assert me.use_of("wild-shape") == 1


def test_a_bards_spells_reach_further() -> None:
    assert {"fireball", "spirit-guardians"} <= set(ch.castable(hero("bard", 6)))
    own = hero("bard", 6, options={"magical-discoveries": "counterspell, revivify"})
    assert {"counterspell", "revivify"} <= set(ch.castable(own))
    assert "wall-of-force" in hero("bard", 10, spells=["wall-of-force"])["prepared"]


# --- before, after and outside a fight -------------------------------------------------------


def _fight(pc: dict[str, Any], foe: dict[str, Any]) -> Any:
    from uro_core.rulesets.base import EncounterCtx

    sides = [
        Combatant(actor_id="a:pc", team="x", is_pc=True, sheet=pc),
        Combatant(actor_id="a:foe", team="y", sheet=foe),
    ]
    return R.start_encounter(EncounterCtx(encounter_id="e", combatants=sides), Rng(1))


def test_no_one_wins_over_the_dead() -> None:
    ogre = {**R.new_character(CharSpec(data={"monster": "ogre"}), Rng(0)), "hps": [0], "hp": 0,
            "dead": True}  # fmt: skip
    st = _fight(hero("fighter"), ogre)
    over = R.is_over(st)
    assert over is not None
    got = R.conclude_encounter(st, over, frozenset({"a:pc"}))["a:pc"]
    assert got["wins"] == 0 and got["xp"] == 0


def test_the_stable_come_round_and_the_dying_go_on_from_where_they_were() -> None:
    died = {"stable": 0, "two": 0, "none": 0}
    for seed in range(60):
        for case in died:
            st = _fight({**hero("fighter"), "rolls": seed},
                        R.new_character(CharSpec(data={"monster": "ogre"}), Rng(0)))  # fmt: skip
            me = st.bodies["a:pc"]
            me.hp, me.stable = 0, case == "stable"
            me.deaths = [0, 2] if case == "two" else [0, 0]
            over = R.is_over(st)
            assert over is not None
            sheet = R.conclude_encounter(st, over, frozenset({"a:pc"}))["a:pc"]
            died[case] += sheet["dead"]
    assert died["stable"] == 0 < died["none"] < died["two"]


def test_leaving_a_fight_kills_nobody_and_leaves_nobody_down() -> None:
    st = _fight(hero("fighter"), R.new_character(CharSpec(data={"monster": "ogre"}), Rng(0)))
    st.bodies["a:pc"].hp = 0
    sheet = R.leave_encounter(st, "a:pc")
    assert sheet["hp"] == 1 and not sheet["dead"]


def test_the_dead_try_nothing() -> None:
    def tried(sheet: dict[str, Any], stat: str, seed: int = 0) -> str:
        req = CheckRequest(actor_id="a", stat=stat, difficulty="easy", sheet=sheet)
        return R.resolve_check(req, Rng(seed)).outcome

    dead = {**hero("fighter"), "hp": 0, "dead": True}
    assert {tried(dead, "athletics", s) for s in range(20)} == {"failure"}
    goblins = R.new_character(CharSpec(data={"monster": "goblin-warrior", "count": 3}), Rng(0))
    goblins["hps"][0] = 0
    assert "success" in {tried(goblins, "dex", s) for s in range(20)}


@pytest.mark.parametrize("own", [c for c in ch.CLASSES if c in ch.CASTING])
def test_the_narrator_is_told_whole_names(own: str) -> None:
    for n in (1, 5, 11, 20):
        sheet = hero(own, n)
        lines = R.sheet_lines(sheet)
        assert len(lines) <= 12 and all(len(x) <= 300 for x in lines)
        told = {x for line in lines if line.startswith("Can cast")
                for x in line.split(": ", 1)[1].split(", ")}  # fmt: skip
        names = {fg.table("spells")[s]["name"] for s in ch.castable(sheet)}
        assert told <= names
        if any(x.startswith("Can cast only") for x in lines):
            assert told == names


# --- stat blocks and items -------------------------------------------------------------------


def test_a_shadow_takes_strength_not_lives() -> None:
    play, me, (foe,) = scene(hero("fighter"), "shadow", d20s=[18])
    me.hp = 1
    play.perform(foe, act_of("shadow", "Draining Swipe"), ["me"])
    assert me.hp == 0 and not me.dead
    assert any(o["op"] == "dies_at_zero" for o in act_of("gibbering-mouther", "Bite").ops())


@pytest.mark.parametrize("age", ["brass-dragon-wyrmling", "ancient-brass-dragon"])
def test_a_blow_wakes_the_sleeper(age: str) -> None:
    play, me, (foe,) = scene(hero("cleric", 11), age, d20s=[1, 1])
    play.perform(foe, act_of(age, "Sleep Breath"), ["me"], me.pos)
    play.finish(me)
    play.finish(me)
    assert any("unconscious" in e.conditions for e in me.effects)
    play.hurt(me, [(3, "slashing")], foe)
    assert not any("unconscious" in e.conditions for e in me.effects)


def test_a_wisp_feeds_on_the_fallen_only() -> None:
    eat = act_of("will-o-wisp", "Consume Life")
    play, me, (foe,) = scene(hero("fighter"), "will-o-wisp", d20s=[1])
    foe.hp = 5
    assert not planner.usable(play, foe, eat, me)
    me.hp = 0
    assert planner.usable(play, foe, eat, me)
    play.perform(foe, eat, ["me"])
    assert me.dead and foe.hp > 5


def test_dragons_mind_their_own() -> None:
    play, me, (dragon,) = scene(hero("fighter"), "ancient-blue-dragon", apart=8)
    knight = from_monster("knight", "k", "k", "theirs")
    knight.pos = (6, 8)
    play.st.bodies["k"] = knight
    alone = planner._spot(play, dragon, fg.spell("shatter"), [me])[1]
    assert alone > 0  # it goes off to the side, where it catches the fighter alone
    for i, at in enumerate([(4, 7), (4, 9), (6, 7), (6, 9), (4, 8), (5, 7), (5, 9)]):
        play.st.bodies[f"k{i}"] = crowd = from_monster("knight", f"k{i}", f"k{i}", "theirs")
        crowd.pos = at
    alone = planner._spot(play, dragon, fg.spell("shatter"), [me])[1]
    for i in range(7):
        play.st.bodies[f"k{i}"].pos = (20, 2)
    assert alone < planner._spot(play, dragon, fg.spell("shatter"), [me])[1]


def test_either_damage_is_not_both() -> None:
    play, me, (foe,) = scene(hero("fighter", 11), "mimic", d20s=[18, 18])
    play.perform(foe, act_of("mimic", "Bite"), ["me"])
    assert any("me takes 6 piercing, 3 acid" in x for x in play.log)
    play.afflict(me, "grappled", foe, {})
    play.perform(foe, act_of("mimic", "Bite"), ["me"])
    assert any("me takes 9 piercing, 3 acid" in x for x in play.log)
    assert len(act_of("swarm-of-venomous-snakes", "Bites").hit) == 2


def test_who_is_exempt_is_passed_by() -> None:
    play, me, (lich, zombie) = scene(hero("fighter"), "lich", "zombie")
    play.perform(lich, act_of("lich", "Disrupt Life"), [], lich.pos)
    assert zombie.hp == zombie.max_hp and me.hp < me.max_hp
    play, me, (vrock, dretch) = scene(hero("fighter"), "vrock", "dretch")
    play.perform(vrock, act_of("vrock", "Stunning Screech"), [], vrock.pos)
    assert not play.is_(dretch, "stunned")
    play, me, (ghoul,) = scene(hero("fighter", species="elf"), "ghoul", d20s=[18, 1])
    play.perform(ghoul, act_of("ghoul", "Claw"), ["me"])
    assert me.hp < me.max_hp and not play.is_(me, "paralyzed")


def test_sentences_say_what_they_say() -> None:
    play, me, (ravens,) = scene(hero("fighter"), "swarm-of-ravens", d20s=[1])
    play.perform(ravens, act_of("swarm-of-ravens", "Cacophony"), ["me"])
    assert not ravens.effects and {m["k"] for e in me.effects for m in e.mods} == {"dis"}
    play, me, (mantle,) = scene(hero("fighter"), "darkmantle", d20s=[18, 18, 18])
    play.perform(mantle, act_of("darkmantle", "Crush"), ["me"])
    assert not play.is_(me, "blinded")
    play.fell(me, mantle)
    play.perform(mantle, act_of("darkmantle", "Crush"), ["me"])
    assert play.is_(me, "blinded")
    play, me, (lich,) = scene(hero("fighter"), "lich")
    play.perform(lich, act_of("lich", "Deathly Teleport"), ["me"])
    assert any("necrotic (Deathly Teleport)" in x for x in play.log)
    fly = act_of("adult-blue-dragon", "Cloaked Flight").ops()
    assert {"op": "do", "move": 0.5, "free": False} in fly


def test_a_rare_save_is_not_one_each_turn() -> None:
    mind = next(o for o in act_of("aboleth", "Dominate Mind").fail if o["op"] == "condition")
    assert mind["save_on_damage"] and not mind.get("save_ends")
    assert not any(o.get("save_ends") for o in act_of("death-dog", "Bite").ops())


def test_a_vampire_bites_whoever_cannot_resist() -> None:
    for condition in ("paralyzed", "stunned", "grappled", "restrained"):
        play, me, (foe,) = scene(hero("fighter"), "vampire")
        assert not planner.usable(play, foe, act_of("vampire", "Bite"), me)
        play.afflict(me, condition, foe, ROUND)
        assert planner.usable(play, foe, act_of("vampire", "Bite"), me)


def test_a_priest_keeps_the_spell_it_is_holding() -> None:
    play, _me, (foe,) = scene(hero("fighter", 5), "priest", apart=2)
    play.cast(foe, "spirit-guardians", [], level=3, free=True)
    for _ in range(3):
        play.begin(foe)
        planner.turn(play, foe)
        assert foe.conc.get("spell") == "spirit-guardians"


def test_items_keep_to_their_conditions() -> None:
    def ac(armor: str, thing: str, ranged: bool = False) -> int:
        sheet = hero("fighter", style="archery", armor=armor, shield=False, items=[thing])
        sheet["attuned"] = [thing]
        play, me, _ = scene(sheet, "ogre")
        return play.ac(me, ranged)

    assert ac("chain-mail", "bracers-of-defense") == 16
    assert ac("", "bracers-of-defense") == ac("", "rod-of-alertness") + 2
    assert ac("chain-mail", "arrow-catching-shield") == 16
    assert ac("chain-mail", "arrow-catching-shield", True) == 18
    staff, ring = item("staff-of-power"), item("ring-of-elemental-command@water")
    assert staff and ring
    assert {(m["k"], m["v"]) for m in staff.mods} == {("ac", 2), ("save", 2), ("attack", 2)}
    assert "ice-storm" in ring.spells and not any(m["k"] in ("fly", "immune") for m in ring.mods)
    sheet = hero("fighter", 5, items=["potion-of-poison"])
    play, me, _ = scene(sheet, "ogre", d20s=[20])
    step(play, me, "item:potion-of-poison", None, {})
    assert me.hp == me.max_hp - 12 and not play.is_(me, "poisoned")


def test_text_goes_on_over_a_page() -> None:
    rows = {r["id"]: r for r in fg.rows("spells")}
    assert rows["create-undead"]["higher"].endswith("stat blocks.")
    assert not any("claws retract" in t for r in fg.rows("magic_items")
                   if r["id"] == "armor-of-resistance" for t in r["text"])  # fmt: skip


def test_loaded_dice_are_still_counted() -> None:
    dice = fg.Dice(Loaded([7]))
    assert dice.d20() == 7 and dice.thrown == 1


def test_every_feature_offered_is_one_a_turn_may_hold() -> None:
    for own in ch.CLASSES:
        play, me, _ = scene(hero(own, 20), "ogre")
        me.hp -= 1
        for state in range(2):
            for key in uses_now(play, me):
                assert key in USES
            me.sheet["uses"] = {k: n * state for k, n in me.sheet["uses"].items()}
