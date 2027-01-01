"""What a player names outside a fight (D-153, D-154, D-155): found, paid for, done, or refused."""

from __future__ import annotations

from typing import Any

import pytest
from test_rules import R, hero
from uro_5e import powers
from uro_core.rulesets.base import (
    CharSpec,
    CharSpecError,
    CheckRequest,
    CheckResult,
    Combatant,
    EncounterCtx,
    EncounterOutcome,
    answered,
)
from uro_core.rulesets.rng import Rng


def say(sheet: dict[str, Any], words: str, seed: int = 1, **others: dict[str, Any]) -> CheckResult:
    return R.resolve_check(
        CheckRequest(
            sheet=sheet,
            stat="use-power",
            context=words,
            target=next(iter(others), ""),
            others=others,
        ),
        Rng(seed),
    )


def block(monster: str, **more: Any) -> dict[str, Any]:
    return {**R.new_character(CharSpec(data={"monster": monster}), Rng(0)), **more}


def test_a_spell_costs_its_slot_and_is_told() -> None:
    me = hero("wizard", 3, spells=["detect-magic", "misty-step"])
    got = say(me, "casts Detect Magic over the altar")
    assert got.outcome == "success" and got.sheet
    assert got.sheet["slots"]["1"] == me["slots"]["1"] - 1
    assert "sense the presence of magical effects" in got.trace
    # as a ritual it costs nothing, and a bigger slot costs the bigger slot
    ritual = say(me, "Detect Magic, as a ritual")
    assert ritual.sheet and ritual.sheet["slots"] == me["slots"] and "ritual" in ritual.trace
    higher = say(me, "detect magic with a 2nd-level slot")
    assert higher.sheet and higher.sheet["slots"]["2"] == me["slots"]["2"] - 1


@pytest.mark.parametrize(
    ("words", "why"),
    [
        ("casts Wish", "don't have that spell"),
        ("does a little dance", "nothing they have"),
        ("", "nothing they have"),
        ("Action Surge", "for a fight"),
    ],
)
def test_what_they_cant_do_costs_nothing(words: str, why: str) -> None:
    got = say(hero("fighter", 2), words)
    assert got.outcome == "failure" and got.sheet is None and why in got.trace
    assert got.player_view and why in got.player_view["says"]


def test_no_slot_no_spell() -> None:
    me = hero("wizard", 1, spells=["detect-magic"])
    me["slots"] = {"1": 0}
    got = say(me, "Detect Magic")
    assert got.sheet is None and "no spell slot left" in got.trace


def test_names_as_people_say_them() -> None:
    me = hero("cleric", 5, spells=["cure-wounds", "detect-magic"])
    me["pack"] = {"potion-of-greater-healing": 1, "spell-scroll@fireball": 1}
    for words, want in {
        "drinks a healing potion": "potion-of-greater-healing",
        "my potion of greater healing": "potion-of-greater-healing",
        "reads the fireball scroll": "spell-scroll@fireball",
        "the scroll of fireball": "spell-scroll@fireball",
        "cure wound on Tobin": "cure-wounds",
        "Detect Magic in the dim light": "detect-magic",
        "fireball": "fireball",  # the spell, which they don't have
    }.items():
        got = powers.named(me, words)
        assert got and got.id == want, (words, got)
    assert powers.level_said("at level 3") == 3 == powers.level_said("a 3rd-level slot")
    assert powers.level_said("with three friends") == 0


def test_a_potion_is_drunk_or_given() -> None:
    me, tobin = hero("rogue"), block("guard", hps=[2], hp=2)
    me["hp"] = 1
    got = say(me, "drink my healing potion")
    assert got.sheet and got.sheet["hp"] > 1 and got.sheet["pack"]["potion-of-healing"] == 0
    got = say(me, "give him my healing potion", **{"a:tobin": tobin})
    assert got.sheet and got.sheet["hp"] == 1 and got.sheet["pack"]["potion-of-healing"] == 0
    assert got.others["a:tobin"]["hp"] > 2


def test_a_friend_is_healed_and_warded() -> None:
    me = hero("cleric", 5, spells=["cure-wounds", "aid"])
    guard, pal = block("guard", hps=[3], hp=3), hero("fighter", 3)
    got = say(me, "Cure Wounds", **{"a:g": guard})
    assert got.others["a:g"]["hp"] > 3 and "a:g" in got.trace
    got = say(me, "Aid", pal=pal)
    assert got.others["pal"]["hp"] == pal["hp"] + 5 and got.sheet
    assert got.sheet["hp"] == me["hp"] + 5  # it reaches three, and they are two


def test_lay_on_hands_on_a_friend() -> None:
    me, guard = hero("paladin", 3), block("guard", hps=[3], hp=3)
    got = say(me, "lays on hands", **{"a:g": guard})
    assert got.others["a:g"]["hp"] == 11 and got.sheet
    assert got.sheet["uses"]["lay-on-hands"] == 15 - 8


def test_nobody_is_hurt_by_a_word() -> None:
    me, guard = hero("wizard", 5, spells=["fireball", "charm-person", "sleep"]), block("guard")
    got = say(me, "Fireball", **{"a:g": guard})
    assert got.outcome == "failure" and got.others == {} and got.sheet is None
    assert "starts a fight" in got.trace
    # with no one in the way it is a spell like another
    alone = say(me, "Fireball at the barn door")
    assert alone.sheet and alone.sheet["slots"]["3"] == me["slots"]["3"] - 1


def test_a_charm_is_saved_against_and_told() -> None:
    me, guard = hero("wizard", 5, spells=["charm-person"]), block("guard")
    told = {say(me, "Charm Person", seed, **{"a:g": guard}).outcome for seed in range(20)}
    assert told == {"success", "failure"}
    one = say(me, "Charm Person", 3, **{"a:g": guard})
    assert one.others == {} and one.sheet and one.sheet["slots"]["1"] == me["slots"]["1"] - 1
    wolf = say(me, "Charm Person", 3, **{"a:w": block("wolf")})
    assert wolf.outcome == "failure"  # it takes a Humanoid


def test_an_answer_can_be_for_a_friend_too() -> None:
    me, guard = hero("cleric", 3, spells=["cure-wounds"]), block("guard", hps=[3], hp=3)
    got = answered(R, me, "cast", {"spell": "cure-wounds", "target": "a:g"}, {"a:g": guard})
    assert got.others["a:g"]["hp"] > 3 and got.sheet["slots"]["1"] == me["slots"]["1"] - 1
    got = answered(R, me, "use", {"item": "potion-of-healing", "target": "a:g"}, {"a:g": guard})
    assert got.others["a:g"]["hp"] > 3
    with pytest.raises(CharSpecError, match="attack"):
        wizard = hero("wizard", 1, spells=["magic-missile"])
        answered(R, wizard, "cast", {"spell": "magic-missile", "target": "a:g"}, {"a:g": guard})


def test_a_night_takes_a_day_and_an_hour_doesnt() -> None:
    me = hero("wizard", 3)
    me["slots"], me["hp"] = {"1": 0, "2": 0}, 2
    for answer, days in (({"rest": "long"}, 1), ({"rest": "short"}, 0)):
        assert answered(R, me, "rest", answer).days == days
    for words, days in (("long", 1), ("sleeps till dawn", 1), ("short", 0), ("an hour", 0)):
        got = R.resolve_check(CheckRequest(sheet=me, stat="rest", context=words), Rng(1))
        assert got.days == days and got.sheet
        assert (got.sheet["slots"]["2"] == 2) is bool(days) and got.sheet["hp"] > 2


def test_a_friend_who_falls_is_wounded_not_dead() -> None:
    sides = [
        Combatant(actor_id="me", team="ours", sheet=hero("fighter", 3), is_pc=True),
        Combatant(actor_id="pal", team="ours", sheet=block("guard")),
        Combatant(actor_id="them", team="theirs", sheet=block("bandit")),
    ]
    st = R.start_encounter(EncounterCtx(encounter_id="e", combatants=sides), Rng(1))
    for who in ("pal", "them"):
        body = st.bodies[who]  # type: ignore[attr-defined]
        body.hp, body.dead = 0, True
    over = EncounterOutcome(winner_team="ours", survivors=["me"])
    final = R.conclude_encounter(st, over, frozenset({"me"}))
    assert final["pal"]["hp"] == 1 and not final["pal"]["dead"]
    assert final["them"]["hp"] == 0 and final["them"]["dead"]
