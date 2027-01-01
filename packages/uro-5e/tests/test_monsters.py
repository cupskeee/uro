"""Stat blocks: what the compiler reads and how a creature uses it. Found by the audit of 2027."""

from __future__ import annotations

from typing import Any

import pytest
from test_rules import Loaded, R, hero, scene
from uro_5e import fight as fg
from uro_5e import planner
from uro_5e.bodies import from_character, from_monster
from uro_5e.compile import Act, endless, monster
from uro_5e.content import rows, table
from uro_5e.steps import legal, step
from uro_core.rulesets.base import CharSpec, Combatant, EncounterOutcome
from uro_core.rulesets.rng import Rng

# read by the engine where they matter, not one op at a time
READ_ELSEWHERE = {"damage", "half", "once_a_round", "flavor", "immune_after", "parry", "only",
                  "belly_opens", "regurgitate", "belly"}  # fmt: skip


def every_act() -> list[tuple[str, Act]]:
    out = []
    for m in rows("monsters"):
        st = monster(m["id"])
        out += [(m["id"], a) for a in (*st.actions, *st.bonus, *st.reactions, *st.legendary)]
    return out


def act_of(monster_id: str, name: str) -> Act:
    return next(a for m, a in every_act() if m == monster_id and a.name == name)


def foe_of(play: fg.Play, monster_id: str, at: tuple[int, int] = (6, 8)) -> fg.Body:
    b = from_monster(monster_id, "it", "it", "theirs")
    b.pos = at
    play.st.bodies["it"] = b
    play.st.order.append("it")
    return b


# --- what is read ----------------------------------------------------------------------------


def test_every_effect_read_has_something_that_does_it() -> None:
    missing = {
        o["op"] for _, a in every_act() for o in a.ops() if not hasattr(fg.Play, f"op_{o['op']}")
    }
    assert missing <= READ_ELSEWHERE


def test_every_condition_has_an_end() -> None:
    """Three don't: an otyugh's disease, a death dog's poison (a save a day) and a ghost's
    possession, whose text has none in a fight."""
    left = {(m, a.name) for m, a in every_act() for o in a.ops() if endless(o)}
    assert left == {("otyugh", "Bite"), ("death-dog", "Bite"), ("ghost", "Possession")}


def test_no_save_is_below_its_ability() -> None:
    for m in rows("monsters"):
        for a, score in m["abilities"].items():
            assert m["saves"][a] >= (score - 10) // 2, m["name"]


def test_every_line_is_a_line() -> None:
    for name, act in every_act():
        if "-wide Line" in act.text:
            assert act.target["area"]["shape"] == "line", (name, act.name)


@pytest.mark.parametrize(
    ("monster_id", "attacks"),
    [("medusa", [3, 3]), ("barbed-devil", [2, 2]), ("tarrasque", [4]), ("hydra", [5]),
     ("clay-golem", [2]), ("adult-red-dragon", [3]), ("scout", [2])],
)  # fmt: skip
def test_a_multiattack_is_as_many_as_it_says(monster_id: str, attacks: list[int]) -> None:
    ways = monster(monster_id).multi["ways"]
    assert [sum("atk" in st for st in way) for way in ways] == attacks


# --- what it does ----------------------------------------------------------------------------


def test_a_line_breath_burns_everyone_in_line() -> None:
    play, me, _ = scene(hero("fighter", 5), "commoner", d20s=[1] * 4)
    me.pos = (8, 8)
    pal = from_character(hero("wizard", 9), "pal", "ours")
    pal.pos, play.st.bodies["pal"] = (11, 8), pal
    dragon = foe_of(play, "adult-blue-dragon", (2, 7))
    play.perform(dragon, act_of("adult-blue-dragon", "Lightning Breath"), ["me"], (11, 8))
    assert me.hp < me.max_hp and pal.hp < pal.max_hp


def test_nothing_is_swallowed_that_isnt_held() -> None:
    play, me, _ = scene(hero("fighter", 5), "commoner")
    worm = foe_of(play, "behir")
    swallow = act_of("behir", "Swallow")
    assert not planner.usable(play, worm, swallow, me)
    play.afflict(me, "grappled", worm, {}, escape={"dc": 15, "skill": "athletics"})
    assert planner.usable(play, worm, swallow, me)


def test_being_swallowed_hurts_each_turn_until_it_dies() -> None:
    play, me, _ = scene(hero("fighter", 8), "commoner", d20s=[1])
    worm = foe_of(play, "purple-worm")
    play.afflict(me, "grappled", worm, {}, escape={"dc": 15, "skill": "athletics"})
    play.perform(worm, next(a for a in monster("purple-worm").bonus + monster("purple-worm").actions
                            if a.name == "Swallow"), ["me"])  # fmt: skip
    assert play.is_(me, "swallowed") and play.is_(me, "blinded") and not play.is_(me, "grappled")
    hp = me.hp
    play.begin(worm)
    assert hp - me.hp == 5 * 3
    play.die(worm)
    assert not play.is_(me, "swallowed") and not play.is_(me, "restrained")


def test_what_a_grapple_brings_ends_with_it() -> None:
    play, me, _ = scene(hero("fighter", 8), "commoner", d20s=[1])
    water = foe_of(play, "water-elemental")
    play.perform(water, act_of("water-elemental", "Whelm"), ["me"])
    assert play.is_(me, "restrained")
    grip = next(e for e in me.effects if "grappled" in e.conditions)
    play.drop(me, grip, "")
    hp = me.hp
    play.begin(water)
    assert not me.effects and me.hp == hp


def test_a_web_can_be_cut() -> None:
    play, me, _ = scene(hero("fighter", 5), "commoner", d20s=[1, 15])
    spider = foe_of(play, "giant-spider", (10, 8))
    play.perform(spider, act_of("giant-spider", "Web"), ["me"])
    assert play.is_(me, "restrained") and "escape" in {a.kind for a in legal(play, me)}
    step(play, me, "escape", None, {})
    assert not play.is_(me, "restrained")


def test_a_bite_paralyzes_only_whom_it_brings_down() -> None:
    play, me, _ = scene(hero("fighter", 8), "commoner", d20s=[19])
    spider = foe_of(play, "phase-spider")
    play.attack(spider, me, act_of("phase-spider", "Bite"))
    assert me.up and not me.effects
    me.hp = 1
    play.rng = Loaded([19])
    play.attack(spider, me, act_of("phase-spider", "Bite"))
    assert me.stable and play.is_(me, "poisoned") and play.is_(me, "paralyzed")


def test_failing_by_five_is_worse() -> None:
    def sting(roll: int) -> tuple[fg.Play, fg.Body]:
        play, me, _ = scene(hero("fighter", 5), "commoner", d20s=[19, roll])
        me.saves["con"] = 0
        play.attack(foe_of(play, "homunculus"), me, act_of("homunculus", "Bite"))
        return play, me

    play, me = sting(10)  # DC 12
    assert play.is_(me, "poisoned") and not play.is_(me, "unconscious")
    play, me = sting(2)
    assert play.is_(me, "unconscious")
    play.hurt(me, [(1, "fire")], None)
    assert not play.is_(me, "unconscious") and play.is_(me, "poisoned")


def test_or_so_much_if_takes_the_first_ones_place() -> None:
    play, me, _ = scene(hero("fighter", 8), "commoner", d20s=[18, 18, 18, 18])
    swarm = foe_of(play, "swarm-of-bats")
    play.attack(swarm, me, act_of("swarm-of-bats", "Bites"))
    assert me.max_hp - me.hp == 2 * 3
    me.hp, swarm.hp = me.max_hp, 1
    play.attack(swarm, me, act_of("swarm-of-bats", "Bites"))
    assert me.max_hp - me.hp == 3


def test_a_word_for_the_nearly_dead_and_another_for_the_rest() -> None:
    play, me, _ = scene(hero("fighter", 8), "commoner", d20s=[1, 1])
    hag = foe_of(play, "sea-hag")
    glare = act_of("sea-hag", "Death Glare")
    play.perform(hag, glare, ["me"])
    assert me.max_hp - me.hp == 9
    me.hp = 15
    play.perform(hag, glare, ["me"])
    assert me.hp == 0 and not me.dead


def test_a_war_cry_is_for_its_own_side() -> None:
    play, me, _ = scene(hero("fighter", 8), "commoner", apart=12)
    giant = foe_of(play, "frost-giant", (8, 8))
    play.begin(giant)
    planner.turn(play, giant)
    assert giant.temp and not me.temp


def test_a_burned_troll_doesnt_heal_once() -> None:
    play, me, (troll,) = scene(hero("fighter"), "troll")
    play.hurt(troll, [(30, "fire")], me)
    play.begin(troll)
    assert troll.hp == troll.max_hp - 30
    play.begin(troll)
    assert troll.hp == troll.max_hp - 15


def test_a_fear_aura_reaches_as_far_as_it_says() -> None:
    play, me, _ = scene(hero("fighter", 8), "commoner", d20s=[1])
    foe_of(play, "pit-fiend", (9, 7))
    play.begin(me)
    assert play.is_(me, "frightened")


def test_the_sphinx_roars_three_ways() -> None:
    play, me, _ = scene(hero("fighter", 20), "commoner", d20s=[1] * 6)
    me.sheet["uses"] = {}
    sphinx = foe_of(play, "sphinx-of-valor")
    roar = next(a for a in play.acts_of(sphinx) if a.name == "Roar")
    play.perform(sphinx, roar, ["me"])
    assert play.is_(me, "frightened") and not play.is_(me, "paralyzed") and me.hp == me.max_hp
    play.perform(sphinx, roar, ["me"])
    assert play.is_(me, "paralyzed")
    play.perform(sphinx, roar, ["me"])
    assert me.hp < me.max_hp


def test_a_lich_keeps_a_counterspell_by() -> None:
    play, me, _ = scene(hero("wizard", 9), "commoner", d20s=[1], apart=8)
    lich = foe_of(play, "lich", (12, 8))
    step(play, me, "cast:fireball", "it", {})
    assert lich.hp == lich.max_hp and not lich.reaction


# --- after and between fights ----------------------------------------------------------------


def test_who_falls_alone_is_settled_when_the_fight_is() -> None:
    sheet = hero("fighter", 5)
    foe = R.new_character(CharSpec(data={"monster": "ogre"}), Rng(0))
    fates = set()
    for seed in range(12):
        people = [Combatant(actor_id="a:pc", team="x", is_pc=True, sheet={**sheet, "rolls": seed}),
                  Combatant(actor_id="a:foe", team="y", sheet=foe)]  # fmt: skip
        st = fg.build("e", people, Rng(seed), None)
        st.bodies["a:pc"].hp = 0
        out = EncounterOutcome(winner_team="y", survivors=["a:foe"])
        after = R.conclude_encounter(st, out, frozenset({"a:pc"}))["a:pc"]
        assert after["dead"] or after["hp"] == 1
        fates.add(after["dead"])
    assert fates == {True, False}


def test_time_mends_the_hurt_and_not_the_dead() -> None:
    three = R.new_character(CharSpec(data={"monster": "goblin-warrior", "count": 3}), Rng(0))
    after = R.downtime({**three, "hps": [0, 0, 4]}, 2)
    assert after and after["hps"] == [0, 0, three["max_hp"]]


def test_a_crowd_that_cant_finish_still_names_who_stands() -> None:
    from uro_core.pipeline.encounter import run_encounter

    side = R.new_character(CharSpec(data={"monster": "ancient-red-dragon", "count": 9}), Rng(0))
    people = [Combatant(actor_id=f"a:{t}", team=t, sheet=side) for t in ("x", "y")]
    _, out = run_encounter(R, people, Rng(1), encounter_id="e:1")
    assert out.survivors


def test_a_drain_is_remembered_until_a_long_rest() -> None:
    sheet = {**hero("fighter", 5), "max_lost": 10}
    me = from_character(sheet, "me", "x")
    assert me.max_hp == sheet["max_hp"] - 10
    rested: Any = R.downtime(sheet, 1)
    assert "max_lost" not in rested and table("monsters")
