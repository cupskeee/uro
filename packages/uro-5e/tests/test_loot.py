"""What the story gives and takes ends up on the sheet, and can be put back (D-156)."""

from __future__ import annotations

from typing import Any

import pytest
from test_rules import R, hero
from uro_5e import loot
from uro_core.domain.events import NoticedCue
from uro_core.rulesets.base import CharSpecError, CheckRequest, after_cues, sheet_lines
from uro_core.rulesets.rng import Rng


def after(sheet: dict[str, Any], *cues: tuple[str, str] | tuple[str, str, int]) -> dict[str, Any]:
    told = [
        NoticedCue(key=c[0], text=c[1], count=c[2] if len(c) > 2 else None)  # type: ignore[misc]
        for c in cues
    ]
    return after_cues(R, sheet, told) or sheet


@pytest.mark.parametrize(
    ("text", "count", "worth"),
    [
        ("12 gold pieces", 12, 1200),
        ("3 gold and 5 silver", None, 350),
        ("1,500 gold", None, 150000),
        ("a dozen silver", None, 120),
        ("two hundred gold pieces", 200, 20000),
        ("gold coins", 7, 700),
        ("coins", 4, 400),
        ("a purse of coins", None, 0),
        ("a silver", None, 10),
        ("a purse", None, 0),
    ],
)
def test_money_is_read(text: str, count: int | None, worth: int) -> None:
    assert loot.coppers(text, count) == worth


def test_money_comes_and_goes() -> None:
    me = {**hero("rogue"), "gold": 2}
    got = after(me, ("earned", "5 silver"), ("paid", "1 gold piece"))
    assert (got["gold"], got["coppers"]) == (1, 50)
    assert after(me, ("paid", "90 gold"))["gold"] == 0
    # a gold ring is a ring
    ring = after(me, ("gained", "a gold ring"))
    assert ring["gold"] == 2 and ring["things"] == {"gold ring": 1}


def test_things_go_where_they_belong() -> None:
    me = hero("wizard")
    got = after(
        me,
        ("gained", "a fine longsword"),
        ("gained", "two healing potions"),
        ("gained", "a suit of chain mail"),
        ("gained", "a rusted iron key"),
        ("gained", "torches", 3),
        ("gained", "a scroll of fireball"),
    )
    assert "longsword" in got["weapons"] and got["wielded"] == me["wielded"]
    assert got["pack"]["potion-of-healing"] == me["pack"]["potion-of-healing"] + 2
    assert "chain-mail" in got["armors"] and got["armor"] == me["armor"]
    assert got["things"] == {"rusted iron key": 1, "torches": 3}
    assert got["pack"]["spell-scroll@fireball"] == 1
    gone = after(
        got,
        ("lost", "the rusted iron key"),
        ("lost", "a torch"),
        ("lost", "the longsword"),
        ("lost", "a unicorn"),
    )
    assert gone["things"] == {"torches": 2} and "longsword" not in gone["weapons"]


def test_a_thing_beyond_their_level_sleeps() -> None:
    low, high = (after(hero("fighter", n), ("gained", "a Vorpal Sword")) for n in (1, 17))
    assert low["things"] == {"Vorpal Sword": 1} and low["items"] == []
    assert "sleeps" in low["found"]["said"][0]
    assert high["items"] == ["vorpal-sword"]
    plus = {n: after(hero("fighter", 5), ("gained", f"a longsword +{n}")) for n in (1, 3)}
    assert plus[1]["items"] == ["weapon-1@longsword"] and plus[3]["items"] == []


def test_it_can_be_taken_back_until_something_moves() -> None:
    me = hero("fighter")
    got = after(me, ("gained", "a brass key"), ("paid", "3 gold"))
    (found,) = [c for c in R.pending_choices(got) if c.id == "found"]
    assert found.standing and found.options[0]["what"] == ["gained brass key", "paid 3 gold"]
    back = R.answer_choice(got, "found", {"undo": True})
    assert back == {**me, "rolls": back["rolls"]}
    later = R.answer_choice(got, "equipment", {"drop": "brass key"})
    assert not [c for c in R.pending_choices(later) if c.id == "found"]
    with pytest.raises(CharSpecError):
        R.answer_choice(got, "found", {})


def test_a_potion_drunk_is_gone_once() -> None:
    me = {**hero("fighter"), "hp": 1}
    me["pack"] = {"potion-of-healing": 2}
    drunk = R.resolve_check(
        CheckRequest(sheet=me, stat="use-power", context="healing potion"), Rng(1)
    )
    assert drunk.sheet and drunk.sheet["pack"]["potion-of-healing"] == 1
    told = after(drunk.sheet, ("lost", "the healing potion"))
    assert told["pack"]["potion-of-healing"] == 1 and "just_used" not in told
    assert after(told, ("lost", "a healing potion"))["pack"]["potion-of-healing"] == 0


def test_nothing_said_changes_nothing() -> None:
    me = hero("fighter")
    for text in ("", "the", "a", "...", "x" * 400):
        after(me, ("lost", text), ("paid", text), ("earned", text))
    assert after(me) is me and after(me, ("gained", "")) is me


def test_the_narrator_knows_the_purse_and_the_pack() -> None:
    said = "\n".join(sheet_lines(R, after(hero("rogue"), ("gained", "a brass key"))))
    assert "brass key" in said and "gold in coin" in said


def test_a_world_may_keep_the_story_out_of_the_pack() -> None:
    from uro_5e import Fifth

    assert Fifth({"story_loot": False}).cues() == [] and len(R.cues()) == 4
