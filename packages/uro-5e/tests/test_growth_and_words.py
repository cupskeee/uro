"""Levels from the story (D-157), and the rules' own words to look up (D-158)."""

from __future__ import annotations

import pytest
from test_rules import R, hero
from uro_5e import Fifth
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


@pytest.mark.parametrize(("kind", "entry"), [("spells", "no-such"), ("secrets", ""), ("x", "y")])
def test_what_isnt_there(kind: str, entry: str) -> None:
    assert catalogue(R, kind, entry) is None
