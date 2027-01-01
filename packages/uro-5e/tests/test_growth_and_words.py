"""Levels from the story (D-157), and the rules' own words to look up (D-158)."""

from __future__ import annotations

import pytest
from test_rules import R, hero
from uro_5e import Fifth
from uro_5e.content import rows
from uro_core.rulesets.base import Award, award_for, catalogue


def finish(rules: Fifth, sheet: dict, plot: str) -> dict:  # type: ignore[type-arg]
    award = award_for(rules, {"thread_id": plot, "stakes": "x"})
    return rules.progression(sheet, award) if award else sheet


def test_two_plots_are_a_level_and_one_twice_is_not() -> None:
    me = hero("rogue", 3)
    once = finish(R, me, "t:1")
    assert once["wins"] == 1 and finish(R, once, "t:1") == once
    twice = finish(R, once, "t:2")
    assert twice["levels_ready"] == 1 and twice["wins"] == 0
    assert next(c.id for c in R.pending_choices(twice)) == "level"


def test_by_experience_and_never() -> None:
    by_xp = Fifth({"advancement": "xp"})
    assert finish(by_xp, hero("rogue", 3), "t:1")["xp"] == hero("rogue", 3)["xp"] + 150
    assert award_for(Fifth({"advancement": "none"}), {"thread_id": "t", "stakes": ""}) is None
    assert R.progression(hero("rogue"), Award(data={"levels": 2}))["levels_ready"] == 2


def test_everything_can_be_looked_up() -> None:
    kinds = (catalogue(R) or {})["kinds"]
    assert {k["kind"] for k in kinds if k["secret"]} == {"creatures"}
    for k in kinds:
        entries = (catalogue(R, k["kind"]) or {})["entries"]
        assert entries and all(e["id"] and e["name"] for e in entries)
        for e in entries:
            assert catalogue(R, k["kind"], e["id"]), (k["kind"], e["id"])
    assert len((catalogue(R, "conditions") or {})["entries"]) == 15
    assert "sight" in str(catalogue(R, "conditions", "Blinded"))


@pytest.mark.parametrize(
    ("name", "said"),
    [
        ("Warhorse", {"cost": "400 GP", "carries": "540 lb."}),
        ("Saddle, Military", {"cost": "20 GP", "weight": "30 lb."}),
        ("Sled", {"cost": "20 GP", "weight": "300 lb."}),  # not a kind of saddle
        ("Keelboat", {"cost": "3,000 GP", "speed": "1 mph", "cargo_tons": "1/2", "hp": "100"}),
        ("Inn Stay per Day, Modest", {"cost": "5 SP"}),
        ("Inn Stay per Day, Comfortable", {"cost": "8 SP"}),  # in the table's second half
        ("Meal, Modest", {"cost": "1 SP"}),
        ("Meal, Comfortable", {"cost": "2 SP"}),  # over the page
        ("Wine (bottle), Fine", {"cost": "10 GP"}),
        ("Lifestyle, Wealthy", {"cost": "4 GP per Day"}),
        ("Messenger", {"cost": "2 CP per mile"}),
        ("Spellcasting, Level 4–5", {"cost": "2,000 GP", "where": "Town or city only"}),
        ("Thieves’ Tools", {"cost": "25 GP", "ability": "Dexterity"}),
        ("Dulcimer", {"cost": "25 GP", "weight": "10 lb."}),  # broken over two columns
        ("Bullets, Sling", {"cost": "4 CP", "amount": "20", "weight": "1½ lb."}),
    ],
)
def test_what_things_cost(name: str, said: dict[str, str]) -> None:
    row = catalogue(R, "prices", name) or {}
    assert row["name"] == name and said.items() <= row.items()


def test_the_rules_of_the_road_and_the_market() -> None:
    def rule(entry: str) -> str:
        return str(catalogue(R, "rules", entry))

    assert "['Slow', '200 feet', '2 miles', '18 miles']" in rule("Travel, Travel Pace")
    assert "['Waterborne', 'Special†', '6d6 × 10 feet', '15', '10', '15']" in rule("Travel Pace")
    assert "half its cost when sold" in rule("Selling Equipment")
    assert "four times the normal cost" in rule("Mounts and Vehicles, Barding")
    assert "['9', '120 days', '50,000 GP']" in rule("Scribing Spell Scrolls, Time and Cost")
    assert "['Rare', '50 days', '2,000 GP']" in rule("Crafting Magic Items, Time and Cost")
    assert "Resistance to Fire" in rule("Underwater Combat, Fire Resistance")


@pytest.mark.parametrize("kind", ["prices", "rules"])
def test_each_is_there_once_and_says_something(kind: str) -> None:
    got = rows(kind)
    assert len({r["id"] for r in got}) == len(got)
    assert all(r["cost"] if kind == "prices" else all(r["text"]) and r["text"] for r in got)


@pytest.mark.parametrize(
    ("item", "value"),
    [
        ("Bag of Holding", "400 GP"),
        ("Cloak of Displacement", "4,000 GP"),
        ("Potion of Heroism", "2,000 GP"),  # used up, so half
        ("Dust of Disappearance", "200 GP"),
        ("Marvelous Pigments", "20,000 GP"),
        ("Manual of Golems", "20,000 GP"),
        ("Necklace of Fireballs", "2,000 GP"),
        ("ammunition-1-2-or-3",
         "200 GP (+1), 2,000 GP (+2), or 20,000 GP (+3) for ten pieces, plus the ammunition’s own "
         "cost"),
        ("ammunition-of-slaying", "20,000 GP, plus the ammunition’s own cost"),
        ("Dragon Orb", "Priceless"),
        ("Spell Scroll", "Varies"),
        ("Vorpal Sword", "200,000 GP, plus the weapon’s own cost"),
        ("weapon-1-2-or-3",
         "400 GP (+1), 4,000 GP (+2), or 40,000 GP (+3), plus the weapon’s own cost"),
    ],
)  # fmt: skip
def test_what_a_magic_item_is_worth(item: str, value: str) -> None:
    assert (catalogue(R, "items", item) or {})["value"] == value


def test_a_formula_and_the_rule_after_it_are_two() -> None:
    text = (catalogue(R, "rules", "travel-pace-special-movement") or {})["text"]
    assert text[-2] == "Slow pace = Miles per day × 2/3 (round down)"
    assert text[-1].startswith("If the characters are flying")


@pytest.mark.parametrize(("kind", "entry"), [("spells", "no-such"), ("secrets", ""), ("x", "y")])
def test_what_isnt_there(kind: str, entry: str) -> None:
    assert catalogue(R, kind, entry) is None
