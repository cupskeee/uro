"""Magic items: what is yours always, what must be set going, and what goes with which weapon."""

from __future__ import annotations

import json
import re
from typing import Any

import pytest
from test_rules import R, hero, scene
from uro_5e import fight as fg
from uro_5e.bodies import from_character, passives, weapon_act
from uro_5e.compile import clean
from uro_5e.content import rows
from uro_5e.items import Item, by_hand, item
from uro_5e.steps import legal, step


def has(name: str, class_: str = "fighter", level: int = 5, **more: Any) -> dict[str, Any]:
    it = item(name)
    assert it
    return hero(class_, level, **more) | {
        "items": [name],
        "attuned": [name] if it.attunement else [],
    }


def kinds(sheet: dict[str, Any]) -> set[tuple[str, str]]:
    return {(m["k"], str(m.get("type", m.get("name", "")))) for m in passives(sheet)}


def _walk(value: Any) -> Any:
    if isinstance(value, dict):
        yield value
        value = list(value.values())
    if isinstance(value, list):
        for v in value:
            yield from _walk(v)


@pytest.mark.parametrize("row", rows("magic_items"), ids=lambda r: str(r["id"]))
def test_numbers_set_down_by_hand_are_the_texts_own(row: dict[str, Any]) -> None:
    text = clean(" ".join(row["text"])).replace(" + ", "+")
    hand = by_hand(Item(id=row["id"], name=row["name"], category=row["category"]), "")
    for part in _walk(json.loads(json.dumps(hand))):
        if dice := str(part.get("dice", "")):
            assert re.search(rf"(?<!\d){re.escape(dice)}(?!\d)", text), (row["id"], dice)
        if dc := part.get("dc"):
            assert f"DC {dc}" in text
        for key in ("range", "long"):
            if part.get(key):
                assert str(part[key]) in text


@pytest.mark.parametrize("name", ["vorpal-sword", "instant-fortress", "mirror-of-life-trapping",
                                  "rope-of-climbing", "apparatus-of-the-crab"])  # fmt: skip
def test_what_a_thing_is_proof_against_isnt_its_bearers(name: str) -> None:
    got = item(name)
    assert got and not any(m["k"] in ("immune", "resist") for m in got.mods)


def test_a_gift_of_a_chosen_kind() -> None:
    assert ("resist", "cold") in kinds(has("ring-of-resistance@cold"))
    me = from_character(has("ioun-stone@strength"), "me", "x")
    assert me.abilities["str"] == hero("fighter", 5)["abilities"]["str"] + 2
    assert me.abilities["wis"] == hero("fighter", 5)["abilities"]["wis"]


def test_a_shell_is_raised_once_a_day() -> None:
    play, me, _ = scene(has("armor-of-invulnerability"), "ogre")
    assert play.hurt(me, [(10, "slashing")], None) == 5
    step(play, me, "item:armor-of-invulnerability", None, {})
    assert play.hurt(me, [(10, "slashing")], None) == 0
    play.begin(me)
    with pytest.raises(fg.Refused, match="until dawn"):
        step(play, me, "item:armor-of-invulnerability", None, {})
    assert "item:armor-of-invulnerability" not in {a.kind for a in legal(play, me)}


def test_boots_of_speed_are_clicked_first() -> None:
    play, me, _ = scene(has("boots-of-speed"), "ogre")
    assert play.speed(me) == 30
    step(play, me, "item:boots-of-speed", None, {})
    assert play.speed(me) == 60 and me.bonus == 0


def test_a_flame_tongue_is_lit_and_isnt_a_bow() -> None:
    sheet = has("flame-tongue") | {"weapons": ["longsword", "longbow"], "wielded": "longsword"}
    play, me, (giant,) = scene(sheet, "hill-giant", d20s=[18, 18])
    step(play, me, "attack", "foe0", {"once": True})
    first = giant.max_hp - giant.hp
    step(play, me, "item:flame-tongue", None, {})
    step(play, me, "attack", "foe0", {"once": True})
    assert giant.max_hp - giant.hp == 2 * first + 6
    got = item("flame-tongue")
    assert got and got.suits("longsword") and not got.suits("longbow")
    club = item("thunderous-greatclub")
    assert club and club.suits("greatclub") and not club.suits("club")


def test_an_undead_is_hurt_by_what_hurts_fiends_and_undead() -> None:
    sheet = has("mace-of-disruption") | {"weapons": ["mace"], "wielded": "mace"}
    play, me, (zombie, ogre) = scene(sheet, "ogre-zombie", "ogre", d20s=[18, 18])
    step(play, me, "attack", "foe0", {"once": True})
    play.attack(me, ogre, weapon_act(me, "mace"))
    assert (zombie.max_hp - zombie.hp) - (ogre.max_hp - ogre.hp) == 6


def test_a_dwarven_thrower_hits_harder_thrown() -> None:
    sheet = has("dwarven-thrower") | {"weapons": ["warhammer"], "wielded": "warhammer"}
    play, me, (near, far) = scene(sheet, "hill-giant", "hill-giant", d20s=[15] * 4)
    far.pos = (9, 8)
    near.pos = (4, 8)
    act = weapon_act(me, "warhammer")
    play.attack(me, near, act)
    near.pos = (20, 15)
    play.attack(me, far, act)
    assert (far.max_hp - far.hp) - (near.max_hp - near.hp) == 3


def test_bracers_of_archery_are_for_bows() -> None:
    me = from_character(has("bracers-of-archery"), "me", "x")
    plain = from_character(hero("fighter", 5), "me", "x")
    for weapon, more in (("longbow", 2), ("greatsword", 0)):
        mine, theirs = (weapon_act(b, weapon).hit[0]["dice"] for b in (me, plain))
        assert int(mine.split("+")[1]) - int(theirs.split("+")[1]) == more


def test_a_wand_of_paralysis() -> None:
    play, me, (ogre,) = scene(has("wand-of-paralysis", "wizard"), "ogre", d20s=[1], apart=8)
    step(play, me, "item:wand-of-paralysis", "foe0", {})
    assert play.is_(ogre, "paralyzed") and me.sheet["charges"]["wand-of-paralysis"] == 6


def test_a_staff_strikes_and_casts() -> None:
    sheet = has("staff-of-power", "wizard", 9) | {"weapons": ["quarterstaff"]}
    sheet["wielded"] = "quarterstaff"
    me = from_character(sheet, "me", "x")
    plain = from_character(hero("wizard", 9), "me", "x")
    both = [(weapon_act(b, "quarterstaff").attack or {})["bonus"] for b in (me, plain)]
    assert both[0] == both[1] + 2


# --- drunk and read --------------------------------------------------------------------------


def test_potions_do_what_they_promise() -> None:
    def drink(name: str) -> tuple[fg.Play, fg.Body]:
        sheet = hero("wizard", 5) | {"pack": {name: 1}}
        play, me, _ = scene(sheet, "ogre", apart=9)
        step(play, me, f"item:{name}", "me", {})
        assert me.sheet["pack"][name] == 0
        return play, me

    _, me = drink("potion-of-giant-strength@fire")
    assert me.mod("str") == 7
    play, me = drink("potion-of-resistance@cold")
    assert play.hurt(me, [(10, "cold")], None) == 5
    play, me = drink("potion-of-speed")
    assert play.eff(me, "Haste") and not me.conc
    play, me = drink("potion-of-heroism")
    assert me.temp == 10 and play.eff(me, "Bless") and not me.conc
    play, me = drink("potion-of-invulnerability")
    assert play.hurt(me, [(10, "slashing")], None) == 5


def test_a_scroll_is_read_by_who_has_the_spell_on_their_list() -> None:
    sheet = hero("wizard", 5) | {"pack": {"spell-scroll@fireball": 1}}
    slots = dict(sheet["slots"])
    play, me, (ogre,) = scene(sheet, "ogre", d20s=[1], apart=8)
    step(play, me, "item:spell-scroll@fireball", "foe0", {})
    assert ogre.max_hp - ogre.hp == 24 and me.sheet["slots"] == slots
    assert me.sheet["pack"]["spell-scroll@fireball"] == 0
    play, me, _ = scene(
        hero("fighter", 5) | {"pack": {"spell-scroll@fireball": 1}}, "ogre", apart=8
    )
    with pytest.raises(fg.Refused, match="unreadable"):
        step(play, me, "item:spell-scroll@fireball", "foe0", {})


def test_things_of_a_kind_can_be_picked_up() -> None:
    sheet = R.answer_choice(hero("wizard", 5), "equipment", {"add": "Spell Scroll@Fireball"})
    assert sheet["pack"]["spell-scroll@fireball"] == 1
    sheet = R.answer_choice(sheet, "equipment", {"add": "ring-of-resistance@cold"})
    assert "ring-of-resistance@cold" in sheet["items"]
