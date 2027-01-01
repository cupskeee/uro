"""Danger outside a fight costs hit points (by the SRD's example traps) and never kills."""

from __future__ import annotations

from typing import Any

import pytest
from test_rules import R, hero
from uro_core.rulesets.base import CheckRequest, CheckResult
from uro_core.rulesets.rng import Rng

AFF = {a.id: a for a in R.affordances()}


def face(sheet: dict[str, Any], what: str, context: str = "", seed: int = 1) -> CheckResult:
    a = AFF[what]
    return R.resolve_check(
        CheckRequest(sheet=sheet, stat=a.stat, difficulty=a.difficulty, context=context), Rng(seed)
    )


def lost(sheet: dict[str, Any], got: CheckResult) -> int:
    return int(sheet["hp"] - (got.sheet or sheet)["hp"])


@pytest.mark.parametrize("what", ["dodge-danger", "dodge-danger-deadly", "endure", "endure-deadly"])
def test_a_danger_costs_and_a_save_helps(what: str) -> None:
    me = hero("cleric" if what.startswith("dodge") else "rogue", 10)
    got = [face(me, what, "a falling block", seed) for seed in range(60)]
    failed = [lost(me, g) for g in got if g.outcome == "failure"]
    saved = [lost(me, g) for g in got if g.outcome == "success"]
    assert failed and saved and min(failed) > 0
    assert (max(saved) == 0) is what.startswith("endure")
    assert sum(saved) / len(saved) < sum(failed) / len(failed)


def test_it_grows_with_the_one_who_faces_it() -> None:
    def worst(level: int) -> int:
        me = hero("cleric", level)
        me["hp"] = me["max_hp"] = 300
        return max(lost(me, face(me, "dodge-danger-deadly", "", s)) for s in range(150))

    assert worst(1) <= 20 < worst(5) <= 40 < worst(11) <= 100 < worst(17) <= 180


def test_it_never_kills() -> None:
    me = hero("wizard", 1)
    me["hp"] = 1
    fell = next(
        g
        for g in (face(me, "dodge-danger-deadly", "a cave-in", s) for s in range(40))
        if g.outcome == "failure"
    )
    after = fell.sheet or me
    assert after["hp"] == 1 and not after["dead"] and "NOT dead" in fell.trace


def test_it_is_of_a_kind() -> None:
    dwarf = hero("fighter", 5, species="dwarf")
    traces = [face(dwarf, "endure-deadly", "poison gas", s).trace for s in range(20)]
    assert any("poison" in t.lower() for t in traces)


def test_other_checks_cost_nothing() -> None:
    me = hero("fighter", 5)
    for what in ("athletics", "resist-magic", "perception"):
        assert all(lost(me, face(me, what, "a cliff", s)) == 0 for s in range(20))
