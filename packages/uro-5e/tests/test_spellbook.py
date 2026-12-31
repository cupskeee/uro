"""The authored spells against the rules' own words."""

import json
import re
from typing import Any

import pytest
from uro_5e.compile import CONDITIONS, clean, spell
from uro_5e.content import rows, table
from uro_5e.spellbook import authored


def _walk(value: Any) -> Any:
    if isinstance(value, dict):
        yield value
        for v in value.values():
            yield from _walk(v)
    elif isinstance(value, list):
        for v in value:
            yield from _walk(v)


def _words(spell_id: str) -> str:
    row = table("spells")[spell_id]
    return clean(" ".join([*row["text"], row["higher"], row["range"], row["duration"]]))


def test_every_authored_spell_is_a_spell() -> None:
    assert set(authored()) <= set(table("spells"))


# dice that come from a rule the spell only refers to (falling damage), or from its table
ELSEWHERE = {("reverse-gravity", "10d6"), ("reverse-gravity", "prone")}


@pytest.mark.parametrize("spell_id", sorted(authored()))
def test_its_dice_and_conditions_are_in_its_text(spell_id: str) -> None:
    text = _words(spell_id).replace(" + ", "+")
    fields = json.loads(json.dumps(authored()[spell_id]))
    for part in _walk(fields):
        for key in ("dice", "fuse"):
            dice = str(part.get(key, "")).lstrip("-")
            if dice and (spell_id, dice) not in ELSEWHERE:
                assert re.search(rf"(?<!\d){re.escape(dice)}(?!\d)", text), (spell_id, dice)
        if part.get("op") == "condition" and part["name"].title() in CONDITIONS.split("|"):
            if (spell_id, part["name"]) in ELSEWHERE:
                continue
            assert part["name"].title() in text, (spell_id, part["name"])
        if part.get("op") == "damage" and not part.get("rule"):
            assert part["type"].title() in text, (spell_id, part["type"])
        if part.get("op") == "move":
            assert f"{part['feet']} feet" in text, (spell_id, part)
    if fields.get("save"):
        name = {"str": "Strength", "dex": "Dexterity", "con": "Constitution", "int": "Intelligence",
                "wis": "Wisdom", "cha": "Charisma"}[fields["save"]]  # fmt: skip
        assert f"{name} sav" in text, (spell_id, name)
    if fields.get("attack"):
        assert f"{fields['attack']} spell attack" in text or "ranged spell attack" in text


def test_every_spell_can_be_cast() -> None:
    for row in rows("spells"):
        act = spell(row["id"])
        assert act.ops() or act.zone or act.target.get("summon") or act.target.get("weapon"), row[
            "id"
        ]
