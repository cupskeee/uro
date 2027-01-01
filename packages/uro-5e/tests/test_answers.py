"""Answers to the choices a sheet offers: whatever is sent is taken or refused in words."""

from __future__ import annotations

import json
import random
from typing import Any

import pytest
from test_rules import R, hero
from uro_5e import character as ch
from uro_core.rulesets.base import CharSpec, CharSpecError
from uro_core.rulesets.rng import Rng

JUNK: list[Any] = [None, True, -1, 0, 3, 10**9, 1.5, "", "x", "wish", [], ["x"], [[1]], [None], {},
                   {"a": 1}, "long", "fireball", "longsword", "fighter"]  # fmt: skip
KEYS = ("rest", "hit_dice", "land", "wield", "armor", "shield", "add", "drop", "attune", "spell",
        "level", "ritual", "choice", "item", "spells", "cantrips", "class", "feat", "raises",
        "options", "style", "masteries", "metamagic", "invocations", "expertise", "opportunity",
        "smite", "nonsense")  # fmt: skip


@pytest.mark.parametrize("seed", range(24))
def test_junk_answers_are_refused_in_words(seed: int) -> None:
    r = random.Random(seed)
    sheet = hero(ch.CLASSES[seed % 12], r.choice([1, 5, 11, 18]), items=["wand-of-fireballs"])
    sheet["levels_ready"] = 1
    before = json.dumps(sheet)
    choices = [c.id for c in R.pending_choices(sheet)] + ["class", "nothing", "prepare-bard"]
    for _ in range(120):
        answer = {k: r.choice(JUNK) for k in r.sample(KEYS, r.randint(0, 4))}
        try:
            got = R.answer_choice(sheet, r.choice(choices), answer)
        except CharSpecError as refused:
            assert str(refused)
        else:
            json.dumps(got)
            R.sheet_reads(got)
            R.pending_choices(got)
        assert json.dumps(sheet) == before


@pytest.mark.parametrize("seed", range(24))
def test_junk_specs_are_refused_in_words(seed: int) -> None:
    r = random.Random(1000 + seed)
    fields = list(ch.Spec.model_fields)
    for _ in range(60):
        data = {k: r.choice(JUNK) for k in r.sample(fields, r.randint(1, 4)) if k != "class_"}
        data["class"] = r.choice([*ch.CLASSES, "x"])
        try:
            json.dumps(R.new_character(CharSpec(data=data), Rng(0)))
        except ValueError as refused:  # a spec's own shape is pydantic's to judge, which is one too
            assert str(refused)


def test_what_is_used_up_goes_in_the_pack() -> None:
    sheet = hero("wizard", 5, items=["spell-scroll@fireball", "wand-of-fireballs"])
    assert sheet["pack"]["spell-scroll@fireball"] == 1 and sheet["items"] == ["wand-of-fireballs"]
