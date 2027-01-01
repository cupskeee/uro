"""What the review of play between fights found (2027-01-01), a case for each."""

from __future__ import annotations

from typing import Any

import pytest
from test_loot import after
from test_powers import block
from test_rules import R, hero
from uro_5e import Fifth, loot, powers
from uro_core.rulesets.base import Award, CharSpecError, CheckRequest, CheckResult
from uro_core.rulesets.rng import Rng


def ask(
    sheet: dict[str, Any], words: str, target: str = "", rules: Fifth = R, **others: dict[str, Any]
) -> CheckResult:
    return rules.resolve_check(
        CheckRequest(
            sheet=sheet, stat="use-power", context=words, actor="me", target=target, others=others
        ),
        Rng(1),
    )


def refused(got: CheckResult, why: str = "") -> bool:
    return got.outcome == "failure" and got.sheet is None and not got.others and why in got.trace


# --- whom it is for ---


@pytest.mark.parametrize("words", ["Cure Wounds on Tobin", "give Tobin my healing potion"])
def test_what_is_for_someone_absent_is_not_done_to_oneself(words: str) -> None:
    me = {**hero("cleric", 5, spells=["cure-wounds", "detect-magic"]), "hp": 3}
    assert refused(ask(me, words, "a:tobin"), "within your reach")
    # words for a thing don't stop a spell that is only told
    assert ask(me, "Detect Magic on the altar", "the altar").outcome == "success"


def test_for_oneself_first_then_a_friend() -> None:
    me = {**hero("cleric", 5, spells=["cure-wounds"]), "hp": 3}
    tobin = {**hero("fighter", 3), "hp": 2}
    for words in ("Cure Wounds", "healing potion"):
        got = ask(me, words, "me", tobin=tobin)
        assert got.sheet and got.sheet["hp"] > 3 and not got.others, words


def test_the_dead_are_not_said_to_rise() -> None:
    me = {**hero("cleric", 5, spells=["revivify"]), "gold": 900}
    assert refused(ask(me, "Revivify on Tobin", "a:tobin"), "bring back")
    assert refused(ask(me, "Revivify"), "bring back")


def test_a_friend_may_have_what_the_caster_has() -> None:
    me = hero("wizard", 3, spells=["mage-armor"])
    mine = ask(me, "Mage Armor").sheet
    assert mine is not None and refused(ask(mine, "Mage Armor"), "on you already")
    got = ask(mine, "Mage Armor", "tobin", tobin=hero("rogue", 3))
    assert got.others["tobin"]["lasting"]
    assert refused(ask(mine, "Mage Armor", "tobin", tobin=got.others["tobin"]), "on them already")


def test_the_living_of_a_group_are_healed() -> None:
    me = hero("cleric", 5, spells=["cure-wounds"])
    for hps in ([0, 2, 2], [11, 2, 2]):
        group = {**R.new_character(_guards(3), Rng(0)), "hps": hps, "hp": max(hps)}
        for words in ("Cure Wounds", "healing potion"):
            got = ask(me, words, "g", g=group)
            assert sum(got.others["g"]["hps"]) > sum(hps), (hps, words)
            assert got.others["g"]["hps"][0] == hps[0]


def _guards(n: int) -> Any:
    from uro_core.rulesets.base import CharSpec

    return CharSpec(data={"monster": "guard", "count": n})


# --- things and what they cast ---


@pytest.mark.parametrize("thing", ["spell-scroll@fireball", "spell-scroll@scorching-ray"])
def test_an_attack_scroll_is_never_turned_on_its_reader(thing: str) -> None:
    me = {**hero("wizard", 5), "hp": 20, "pack": {thing: 1}}
    name = thing.partition("@")[2].replace("-", " ")
    got = ask(me, f"reads the scroll of {name} at the barn door", "the barn door")
    assert got.sheet and got.sheet["hp"] == 20 and got.sheet["pack"][thing] == 0
    assert refused(ask(me, f"reads the scroll of {name}", "g", g=block("guard")), "attack")


def test_an_attack_wand_is_never_turned_on_its_bearer() -> None:
    me = {**hero("wizard", 5), "items": ["wand-of-fireballs"], "attuned": ["wand-of-fireballs"]}
    got = ask(me, "uses the Wand of Fireballs on the barn")
    assert got.sheet and got.sheet["hp"] == me["hp"]
    assert got.sheet["charges"]["wand-of-fireballs"] == 6


def test_a_scroll_of_a_long_casting_is_read_with_time_to_spare() -> None:
    me = {**hero("wizard", 5), "pack": {"spell-scroll@identify": 1}}
    got = ask(me, "reads the scroll of Identify")
    assert got.outcome == "success" and got.sheet
    assert got.sheet["pack"]["spell-scroll@identify"] == 0 and got.sheet["slots"] == me["slots"]
    assert refused(ask({**hero("fighter"), "pack": me["pack"]}, "reads the scroll"), "unreadable")


@pytest.mark.parametrize(
    "words",
    [
        "casts Healing Word on Tobin",
        "casts Prayer of Healing",
        "drinks the potion of invisibility",
        "drinks a potion of flying",
    ],
)
def test_what_they_dont_have_uses_up_nothing_else(words: str) -> None:
    assert refused(ask({**hero("wizard"), "hp": 2}, words))


def test_the_spell_named_is_the_one_cast() -> None:
    me = hero("cleric", 10)
    me["items"] = me["attuned"] = ["staff-of-healing"]
    got = ask(me, "Divine Intervention to cast Greater Restoration")
    assert got.sheet and "Greater Restoration" in got.trace
    assert got.sheet["uses"]["divine-intervention"] == 0
    assert refused(ask(me, "Divine Intervention to cast Wall of Fire"), "isn't a cleric spell")
    got = ask(me, "uses the Staff of Healing to cast Lesser Restoration")
    assert got.sheet and "Lesser Restoration" in got.trace
    assert "Cure Wounds" in ask({**me, "hp": 9}, "uses the Staff of Healing to heal myself").trace
    assert refused(ask(me, "uses the Staff of Healing to cast Wall of Fire"), "casts")


def test_the_shape_named_is_the_one_taken() -> None:
    me = hero("druid", 5)
    assert "becomes a Cat" in ask(me, "Wild Shape into a cat to slip past the guard").trace
    assert refused(ask(me, "Wild Shape into a goblin warrior"), "isn't a shape")


def test_font_of_magic_goes_the_way_it_is_asked() -> None:
    me = hero("sorcerer", 9)
    got = ask(me, "Font of Magic to make a level 3 slot")
    assert got.sheet and got.sheet["slots"]["3"] == me["slots"]["3"] + 1
    assert got.sheet["uses"]["sorcery-points"] == 4 and "level 3 slot" in got.trace
    turn = "Font of Magic, turning a level 4 slot into sorcery points"
    assert refused(ask(me, turn), "full")
    spent = {**me, "uses": {**me["uses"], "sorcery-points": 1}}
    got = ask(spent, turn)
    assert got.sheet and got.sheet["uses"]["sorcery-points"] == 5
    assert got.sheet["slots"]["4"] == me["slots"]["4"] - 1


def test_inspiration_nobody_would_keep_costs_nothing() -> None:
    assert refused(ask(hero("bard", 5), "Bardic Inspiration", "w", w=hero("fighter")), "a fight")


# --- what it costs ---


def test_the_slot_named_or_none() -> None:
    me = hero("cleric", 5, spells=["cure-wounds"])
    me |= {"hp": 3, "slots": {"1": 1, "2": 0, "3": 1}}
    assert refused(ask(me, "Cure Wounds at level 2"), "no spell slot left")
    got = ask(me, "Cure Wounds, on the 3rd level of the tower")
    assert got.sheet and got.sheet["slots"] == {"1": 0, "2": 0, "3": 1}
    for words, level in {
        "at level 3": 3, "a level 2 slot": 2, "with a 3rd-level slot": 3, "at 3rd level": 3,
        "a 4th level spell slot": 4, "on level 2 of the keep": 0, "the 3rd level": 0,
    }.items():  # fmt: skip
        assert powers.level_said(words) == level, words


def test_costly_materials_come_from_the_purse() -> None:
    me = {**hero("cleric", 11, spells=["heroes-feast", "gentle-repose"]), "gold": 999}
    assert refused(ask(me, "Heroes' Feast"), "1,000+ GP")
    got = ask({**me, "gold": 1001}, "Heroes' Feast")
    assert got.sheet and (got.sheet["gold"], got.sheet["coppers"]) == (1, 0)
    got = ask(me, "Gentle Repose")
    assert got.sheet and (got.sheet["gold"], got.sheet["coppers"]) == (998, 98)
    free = Fifth({"costly_materials": False})
    got = ask({**me, "gold": 0}, "Heroes' Feast", rules=free)
    assert got.outcome == "success" and got.sheet and got.sheet["gold"] == 0


@pytest.mark.parametrize(
    ("words", "kind"),
    [
        ("a brief rest", "short"), ("a quick rest", "short"), ("rest", "short"), ("", "short"),
        ("catch some sleep until morning", "long"), ("sleep eight hours", "long"),
        ("make camp", "long"), ("long", "long"), ("an hour's breather", "short"),
    ],
)  # fmt: skip
def test_which_rest(words: str, kind: str) -> None:
    assert powers.rest_said(words) == kind


# --- what the story gives and takes ---


@pytest.mark.parametrize(
    "text",
    [
        "a silver plate", "a strip of leather", "a journal bound in leather", "a wolf hide",
        "a wooden splint", "a painting of a longsword", "a broken dagger", "a toy shield",
    ],
)  # fmt: skip
def test_an_everyday_thing_is_kept_as_itself(text: str) -> None:
    me = {**hero("fighter", 5), "armor": "plate-armor", "armors": ["plate-armor"]}
    got = after(me, ("gained", text))
    assert (got["weapons"], got["armors"]) == (me["weapons"], me["armors"])
    assert len(got["things"]) == 1
    assert after(me, ("lost", text)) == me


@pytest.mark.parametrize(
    ("text", "armor"),
    [
        ("a suit of plate armour", "plate-armor"), ("leather armor", "leather-armor"),
        ("a battered suit of leather", "leather-armor"), ("half plate", "half-plate-armor"),
        ("a suit of chain mail", "chain-mail"),
    ],
)  # fmt: skip
def test_armour_said_to_be_armour_is(text: str, armor: str) -> None:
    assert armor in after(hero("rogue", 5), ("gained", text))["armors"]


@pytest.mark.parametrize(
    ("text", "count", "worth"),
    [
        ("twenty-five gold pieces", 25, 2500), ("one hundred fifty gold", 150, 15000),
        ("a hundred and fifty gold", None, 15000), ("3.5 gold", None, 350),
        ("eighteen gold", None, 1800), ("seventy gold", None, 7000),
        ("50 silver coins worth 5 gold", None, 500), ("12 gold pieces", 1, 1200),
        ("two thousand three hundred gold", None, 230000), ("a gold and a silver", None, 110),
        ("a couple of silver", None, 20), ("a purse of gold", None, 0),
        ("a purse of 30 gold", 30, 3000), ("three hundred and five silver", None, 3050),
    ],
)  # fmt: skip
def test_sums_as_prose_says_them(text: str, count: int | None, worth: int) -> None:
    assert loot.coppers(text, count) == worth


def test_a_purse_of_money_is_money() -> None:
    me = {**hero("rogue"), "gold": 1}
    for text in ("a purse of 30 gold", "a small pouch with 30 gold pieces"):
        got = after(me, ("gained", text, 30))
        assert got["gold"] == 31 and not got.get("things"), text
    assert after(me, ("gained", "a map of 30 islands", 30))["things"] == {"map of 30 islands": 1}
    assert after(me, ("gained", "a hundred and fifty nails"))["things"] == {"nails": 150}


def test_a_bonus_is_read_wherever_it_stands() -> None:
    me = hero("fighter", 5)
    got = after(me, ("gained", "a +1 longsword"))
    assert got["items"] == ["weapon-1@longsword"] and "longsword" in got["weapons"]
    assert "shield-1" in after(me, ("gained", "a +1 shield"))["items"]
    got = after(me, ("gained", "a flame tongue longsword"))
    assert got["items"] == ["flame-tongue"] and "longsword" in got["weapons"]
    # rarer than their level: kept by name, and no common one in its place
    got = after(me, ("gained", "a +3 longsword"))
    assert got["items"] == [] and "longsword" not in got["weapons"]
    assert got["things"] == {"+3 longsword": 1}
    high = after(hero("fighter", 17), ("gained", "+2 chain mail"))
    assert high["items"] == ["armor-2@chain-mail"]


def test_all_that_is_sold_goes() -> None:
    me = {**hero("fighter", 5), "weapons": []}
    two = after(me, ("gained", "2 daggers"))
    assert after(two, ("lost", "two daggers"))["weapons"] == []
    four = after(me, ("gained", "daggers", 4))
    gone = after(four, ("lost", "daggers", 4))
    assert gone["weapons"] == [] and gone["things"] == {}
    magic = after(me, ("gained", "a longsword +1"))
    for name in ("the longsword +1", "the longsword"):
        gone = after(magic, ("lost", name))
        assert (gone["items"], gone["weapons"]) == ([], []), name
    # one of their own beside it stays
    both = after({**me, "weapons": ["longsword"]}, ("gained", "a longsword +1"))
    assert after(both, ("lost", "the longsword +1"))["weapons"] == ["longsword"]


@pytest.mark.parametrize("auto", [True, False])
def test_sleeping_magic_wakes(auto: bool) -> None:
    rules = Fifth({"auto_level": auto})
    got = after(hero("fighter", 1), ("gained", "a Vorpal Sword"))
    assert got["things"] == {"Vorpal Sword": 1}
    got = rules.progression(got, Award(data={"levels": 19}))
    while got["levels_ready"]:
        got = rules.answer_choice(got, "level", {})
    assert got["items"] == ["vorpal-sword"] and got["things"] == {}


def test_berries_are_counted_once() -> None:
    made = ask(hero("druid", 3, spells=["goodberry"]), "Goodberry").sheet
    assert made and made["pack"]["goodberry"] == 10
    for text, count in (("goodberry", 10), ("ten goodberries", None)):
        told = after(made, ("gained", text, count))  # type: ignore[arg-type]
        assert told["pack"]["goodberry"] == 10 and not told.get("things")
        assert "just_made" not in told
        assert after(told, ("gained", text, count))["pack"]["goodberry"] == 20  # type: ignore[arg-type]


@pytest.mark.parametrize("data", [{"level": 1}, {"xp": float("inf")}, {"xp": "abc"}, {"wins": -1}])
def test_an_award_it_cant_read_is_refused(data: dict[str, Any]) -> None:
    with pytest.raises(CharSpecError):
        R.progression(hero("fighter"), Award(data=data))
