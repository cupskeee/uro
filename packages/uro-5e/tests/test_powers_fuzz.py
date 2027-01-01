"""Everything a character has, named outside a fight, alone and on a friend: it is done or it is
refused, never a crash, and nobody comes out of it worse."""

from __future__ import annotations

import pytest
from test_powers import block, say
from test_rules import R, hero
from uro_5e import character as ch
from uro_5e import powers
from uro_5e.content import rows, table
from uro_5e.items import item


@pytest.mark.parametrize("name", list(ch.CLASSES))
@pytest.mark.parametrize("level", [1, 9, 20])
def test_every_feature_and_spell(name: str, level: int) -> None:
    me = {**hero(name, level), "hp": 1}
    friends = {"g": block("guard", hps=[1], hp=1), "w": {**hero("fighter", 2), "hp": 1}}
    spells = [s for s, n in ch.spell_list(name, level).items() if n] if name in ch.CASTING else []
    if spells:
        me["known"][name]["prepared"] = spells
    said = [table("spells")[s]["name"] for s in spells]
    for words in [*said, *powers.PEACEFUL, *powers.FIGHTING]:
        for others in ({}, {"g": friends["g"]}, friends):
            got = say(me, words, 5, **others)
            assert got.outcome in ("success", "failure") and got.trace
            if got.sheet is not None:
                assert got.sheet["hp"] >= 1 and not got.sheet["dead"], words
                R.sheet_reads(got.sheet), R.sheet_lines(got.sheet), R.pending_choices(got.sheet)
            for who, after in got.others.items():
                assert after["hp"] >= friends[who]["hp"], words


def test_everything_carried() -> None:
    me = {**hero("wizard", 11), "hp": 5}
    for row in rows("magic_items"):
        it = item(row["id"])
        sheet = {**me, "items": [], "attuned": [], "pack": {}}
        if it and it.one_use:
            sheet["pack"] = {row["id"]: 1}
        else:
            sheet["items"] = sheet["attuned"] = [row["id"]]
        for others in ({}, {"g": block("guard", hps=[1], hp=1)}):
            got = say(sheet, f"uses the {row['name']}", 5, **others)
            assert got.outcome in ("success", "failure"), row["id"]
            assert got.sheet is None or not got.sheet["dead"]
