"""What a player may not do, however it is sent: each was once possible."""

from __future__ import annotations

import random
from typing import Any

import pytest
from test_rules import Loaded, R, hero, scene
from uro_5e import character as ch
from uro_5e import fight as fg
from uro_5e.content import rows
from uro_5e.items import item
from uro_5e.steps import legal, step
from uro_core.pipeline.encounter import ChoiceRefused, TurnChoice, open_fight, take_turn
from uro_core.rulesets.base import CharSpec, Combatant
from uro_core.rulesets.rng import Rng

# --- what is sent ----------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("data", "words"),
    [
        (["x"], "is an object"),
        ({"level": "x"}, "`level` is a whole number"),
        ({"level": [3]}, "`level` is a whole number"),
        ({"level": True}, "`level` is a whole number"),
        ({"targets": 5}, "`targets` is a list"),
        ({"metamagic": 5}, "`metamagic` is a list"),
        ({"amount": "lots"}, "`amount` is a whole number"),
        ({"amount": -500}, "`amount` is a whole number from 1"),
        ({"smite_level": "x"}, "`smite_level` is a whole number"),
        ({"to": [1.5, 2]}, "two whole numbers"),
        ({"spare": ["me"]}, "no option called 'spare'"),
        ({"flurry": True}, "no option called 'flurry'"),
    ],
)
def test_an_option_of_the_wrong_kind_is_refused_by_name(data: Any, words: str) -> None:
    play, me, _ = scene(hero("fighter", 5), "ogre")
    with pytest.raises(fg.Refused, match=words):
        step(play, me, "attack", "foe0", data)


JUNK: list[Any] = [None, True, -1, 0, 10**9, 1.5, "", "x", "me", [], ["me"] * 30, [[1]], {}, [1, 2]]
KEYS = ("to", "at", "weapon", "level", "targets", "metamagic", "amount", "smite", "smite_level",
        "spell", "form", "mastery", "technique", "brutal", "cunning", "shape",
        "nonsense")  # fmt: skip


@pytest.mark.parametrize("seed", range(24))
def test_junk_never_breaks_a_turn(seed: int) -> None:
    """Whatever a client sends is played or refused in words: no other error ever comes out."""
    r = random.Random(seed)
    sheet = hero(ch.CLASSES[seed % 12], r.choice([3, 7, 11, 20]))
    pc = Combatant(actor_id="a:pc", team="x", is_pc=True, sheet=sheet)
    foe = R.new_character(CharSpec(data={"monster": "ogre", "count": 2}), Rng(0))
    s = open_fight(
        R, [pc, Combatant(actor_id="a:foe", team="y", sheet=foe)], Rng(seed), encounter_id="e:1"
    )
    if s.outcome:
        return
    log = [e.payload for e in s.events if e.event_type == "EncounterTurnTaken"]
    kinds = [a.kind for a in s.legal_actions] + ["cast:wish", "item:wand-of-fireballs", "x", ""]
    for _ in range(60):
        steps = [
            {
                "kind": r.choice(kinds),
                "target_id": r.choice(["a:foe", "a:pc", "a:foe#2", "nobody", None, ["a"], 3]),
                "data": {k: r.choice(JUNK) for k in r.sample(KEYS, r.randint(0, 3))},
            }
            for _ in range(r.randint(1, 4))
        ]
        try:
            take_turn(
                R, s.events[0].payload, log, "a:pc", TurnChoice(kind="turn", data={"steps": steps})
            )
        except ChoiceRefused as refused:
            assert str(refused)


# --- what isn't yours ------------------------------------------------------------------------


def test_a_magic_item_works_only_for_who_has_it_and_is_attuned() -> None:
    play, me, _ = scene(hero("wizard", 5), "ogre", apart=5)
    with pytest.raises(fg.Refused, match="you have no Wand of Fireballs"):
        step(play, me, "item:wand-of-fireballs", "foe0", {})
    me.sheet["items"] = ["wand-of-fireballs"]
    with pytest.raises(fg.Refused, match="attuned"):
        step(play, me, "item:wand-of-fireballs", "foe0", {})
    assert "item:wand-of-fireballs" not in {a.kind for a in legal(play, me)}


def test_a_wand_has_its_own_dc_and_charges_that_come_back() -> None:
    sheet = hero("wizard", 5) | {"items": ["wand-of-fireballs"], "attuned": ["wand-of-fireballs"]}
    play, me, (ogre,) = scene(sheet, "ogre", d20s=[15], apart=5)
    ogre.saves["dex"] = 0
    step(play, me, "item:wand-of-fireballs", "foe0", {"level": 5})
    assert ogre.max_hp - ogre.hp == 10 * 3 // 2  # a 15 meets DC 15: half of 8d6 + 2d6
    assert me.sheet["charges"] == {"wand-of-fireballs": 4}
    me.action = 1
    with pytest.raises(fg.Refused, match="at level 3 to 5"):
        step(play, me, "item:wand-of-fireballs", "foe0", {"level": 9})
    rested = ch.long_rest(me.sheet)
    assert 4 < rested["charges"]["wand-of-fireballs"] <= 7  # 1d6 + 1 at dawn


def test_an_item_casts_only_what_its_text_says_you_cast() -> None:
    def spells(item_id: str) -> dict[str, int]:
        got = item(item_id)
        assert got
        return got.spells

    assert spells("brooch-of-shielding") == spells("efreeti-bottle") == {}
    assert spells("staff-of-fire") == {"burning-hands": 1, "wall-of-fire": 4, "fireball": 3}
    assert spells("rod-of-resurrection") == {"heal": 1, "resurrection": 5}
    for row in rows("magic_items"):
        it = item(row["id"])
        if it and not it.one_use and any(it.spells.values()):
            assert it.charges >= min(it.spells.values()), row["id"]


def test_lay_on_hands_keeps_back_what_a_cure_costs() -> None:
    play, me, _ = scene(hero("paladin", 5), "ogre")
    play.hurt(me, [(40, "fire")], None)
    play.afflict(me, "poisoned", me, {})
    step(play, me, "use:lay-on-hands", "me", {"cure": True})
    assert me.use_of("lay-on-hands") == 0 and not play.is_(me, "poisoned")
    assert me.hp == me.max_hp - 40 + 20


def test_a_breath_takes_the_place_of_one_attack() -> None:
    sheet = hero("fighter", 5, species="dragonborn", lineage="red")
    play, me, (ogre,) = scene(sheet, "hill-giant", d20s=[1, 15, 15, 15])
    step(play, me, "attack", "foe0", {"breath": True})
    assert len(play.rolls["me"]) == 1 and me.use_of("breath-weapon") == 2
    assert ogre.hp < ogre.max_hp


# --- shapes ----------------------------------------------------------------------------------


def test_a_beast_casts_nothing_before_druid_18_but_keeps_its_features() -> None:
    play, me, _ = scene(hero("druid", 5), "ogre", apart=5)
    step(play, me, "use:wild-shape", None, {"form": "wolf"})
    with pytest.raises(fg.Refused, match="in this shape"):
        step(play, me, "cast:moonbeam", "foe0", {})
    play.begin(me)
    kinds = {a.kind for a in legal(play, me)}
    assert "use:return-to-form" in kinds and not any(k.startswith("cast:") for k in kinds)


def test_an_act_waits_for_its_recharge() -> None:
    sheet = R.new_character(CharSpec(data={"monster": "young-red-dragon"}), Rng(0))
    st = fg.build("t", [Combatant(actor_id="me", team="x", sheet=sheet, is_pc=True)], Rng(0), None)
    st.bodies["foe"] = fg.from_monster("ogre", "foe", "foe", "y")
    st.bodies["foe"].pos = (st.bodies["me"].pos[0] + 3, st.bodies["me"].pos[1])
    play = fg.Play(st, Loaded())
    me = play.b("me")
    me.spent = [next(a.id for a in play.acts_of(me) if a.recharge)]
    with pytest.raises(fg.Refused, match="hasn't come back"):
        step(play, me, f"act:{me.spent[0]}", "foe", {})


# --- spells ----------------------------------------------------------------------------------


def test_one_creature_is_healed_once_however_often_it_is_named() -> None:
    play, me, _ = scene(hero("cleric", 5, spells=["mass-healing-word"]), "ogre", apart=5)
    me.hp = 1
    step(play, me, "cast:mass-healing-word", None, {"targets": ["me"] * 6})
    assert me.hp == 1 + 2 * 3 + me.mod("wis") + 5  # and the Life domain's 2 + 3


def test_a_spell_on_yourself_stays_on_yourself() -> None:
    play, me, (ogre,) = scene(hero("wizard", 5, spells=["mirror-image"]), "ogre", apart=15)
    step(play, me, "cast:mirror-image", "foe0", {})
    assert play.eff(me, "Mirror Image") and not play.eff(ogre, "Mirror Image")


@pytest.mark.parametrize("at", [[-1, 8], [6, 8], [5, 9]])
def test_nobody_steps_into_a_wall_or_off_the_ground(at: list[int]) -> None:
    play, me, _ = scene(hero("wizard", 5, spells=["misty-step"]), "ogre")  # the ogre is at 6, 8
    play.st.walls = [(5, 9)]
    with pytest.raises(fg.Refused, match="walled or taken"):
        step(play, me, "cast:misty-step", None, {"at": at})


def test_a_smite_counts_as_the_turns_one_slot() -> None:
    play, me, _ = scene(hero("paladin", 5, spells=["cure-wounds"]), "hill-giant", d20s=[15, 15])
    me.sheet["uses"]["free:divine-smite"] = 0
    step(play, me, "attack", "foe0", {"smite": "divine-smite", "once": True})
    me.action = 1
    with pytest.raises(fg.Refused, match="one spell slot a turn"):
        step(play, me, "cast:cure-wounds", "me", {})
    play, me, _ = scene(hero("paladin", 5, spells=["cure-wounds"]), "hill-giant", d20s=[15, 15])
    me.sheet["uses"]["free:divine-smite"] = 0
    step(play, me, "cast:cure-wounds", "me", {})
    me.action = 1
    with pytest.raises(fg.Refused, match="one spell slot a turn"):
        step(play, me, "attack", "foe0", {"smite": "divine-smite"})


def test_true_strike_needs_its_weapon_to_reach() -> None:
    play, me, _ = scene(hero("wizard", 5, cantrips=["true-strike"]), "ogre", apart=18)
    me.sheet["wielded"] = "quarterstaff"
    with pytest.raises(fg.Refused, match="out of reach"):
        step(play, me, "cast:true-strike", "foe0", {})


# --- the order of a turn ---------------------------------------------------------------------


def test_disengage_and_dash_come_before_the_walk_they_are_sent_with() -> None:
    play, me, (ogre,) = scene(hero("fighter", 5), "ogre", d20s=[20])
    step(play, me, "disengage", None, {"to": [1, 8]})
    assert me.pos == (1, 8) and ogre.reaction and me.hp == me.max_hp
    play, me, _ = scene(hero("fighter", 5), "ogre", apart=18)
    step(play, me, "dash", None, {"to": [16, 8]})
    assert me.pos == (16, 8)


def test_a_turn_ends_when_its_taker_cant_act() -> None:
    play, me, _ = scene(hero("fighter", 5), "ogre")
    play.afflict(me, "stunned", me, {})
    with pytest.raises(fg.Refused, match="can't act"):
        step(play, me, "attack", "foe0", {})
