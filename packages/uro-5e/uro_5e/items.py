"""Magic items: what wearing, wielding or using one does, read from its text.

An item's steady gifts (a bonus, a resistance, a score) become modifiers like any other. What it
lets its bearer do (cast a spell, drink it) becomes something to use, with its charges. What neither
covers is told in the item's own words.
"""

from __future__ import annotations

import re
from functools import cache
from typing import Any

from pydantic import BaseModel, Field

from uro_5e.compile import CONDITIONS, DAMAGE, clean, number, read
from uro_5e.content import find, rows, table

Mod = dict[str, Any]
_AB = {"Strength": "str", "Dexterity": "dex", "Constitution": "con", "Intelligence": "int",
       "Wisdom": "wis", "Charisma": "cha"}  # fmt: skip
_GIANT = {"hill": 21, "frost": 23, "stone": 23, "fire": 25, "cloud": 27, "storm": 29}
_HEALS = {"healing": "2d4+2", "greater": "4d4+4", "superior": "8d4+8", "supreme": "10d4+20"}


class Item(BaseModel):
    id: str
    name: str
    category: str
    attunement: bool = False
    plus: int = 0
    mods: list[Mod] = Field(default_factory=list)
    weapon: str = ""  # what it's a kind of: any, sword, a weapon's id
    armor: str = ""
    hit: list[dict[str, Any]] = Field(default_factory=list)
    spells: dict[str, int] = Field(default_factory=dict)  # spell id: charges it costs
    charges: int = 0
    dc: int = 15
    one_use: bool = False
    use: list[dict[str, Any]] = Field(default_factory=list)
    text: str = ""

    @property
    def mechanical(self) -> bool:
        return bool(self.mods or self.plus or self.hit or self.spells or self.use)


def _item(row: dict[str, Any], plus: int = 0, kind: str = "") -> Item:
    text = clean(" ".join(row["text"]))
    it = Item(id=row["id"], name=row["name"], category=row["category"],
              attunement=row["attunement"], text=text, plus=plus)  # fmt: skip
    if row["category"] == "Weapon":
        it.weapon = row["detail"].lower() or "any"
    if row["category"] == "Armor":
        it.armor = row["detail"].lower() or "any"
    for s in re.split(r"(?<=\.)\s+", text):
        _steady(it, s)
    if m := re.search(r"has (\d+)(?: \((\d+d\d+)[^)]*\))? charges", text):
        it.charges = int(m[1])
    if m := re.search(r"save DC (?:of )?(\d+)|DC (\d+)", text):
        it.dc = int(m[1] or m[2])
    if row["category"] in ("Staff", "Wand", "Rod", "Ring", "Wondrous Item", "Potion", "Scroll"):
        for name in sorted((r["name"] for r in rows("spells")), key=len, reverse=True):
            for m in re.finditer(rf"\b{re.escape(name)}\b", text):
                near = text[max(0, m.start() - 160) : m.end() + 40]
                if re.search(r"\bcast|\bspell|charge|effects? of", near):
                    cost = re.search(rf"{re.escape(name)}[^.;,]{{0,30}}?\(?(\d) charges?", text)
                    sid = table("spells").get(
                        re.sub(r"[^a-z0-9]+", "-", name.lower().replace("’", "")).strip("-")
                    )
                    if sid:
                        it.spells[sid["id"]] = int(cost[1]) if cost else 1
                break
    if row["category"] == "Potion":
        it.one_use = True
        if m := re.search(r"regain (?:a number of )?.*?(\d+d\d+ \+ \d+|\d+d\d+)", text):
            it.use.append({"op": "heal", "dice": m[1].replace(" ", "")})
        elif not it.spells:
            it.use = [o for o in read(text) if o["op"] in ("temp", "heal", "condition", "mod")]
            if it.mods:
                it.use.append(
                    {"op": "mod", "mods": it.mods, "until": {"kind": "rounds", "rounds": 600}}
                )
        it.mods = []
    if kind and "giant-strength" in it.id:
        it.mods = [{"k": "score", "ability": "str", "v": _GIANT.get(kind, 21)}]
    return it


def _steady(it: Item, s: str) -> None:
    """One sentence's lasting gift, if it states one."""
    add = it.mods.append
    if m := re.search(r"\+(\d) bonus to attack (?:rolls )?and damage rolls", s):
        it.plus = max(it.plus, int(m[1]))
    elif m := re.search(r"\+(\d) bonus to (?:AC|Armor Class)(?: and saving throws)?", s):
        if it.category == "Armor" and "Shield" not in it.name:
            it.plus = max(it.plus, int(m[1]))
        else:
            add({"k": "ac", "v": int(m[1])})
        if "saving throws" in m[0]:
            add({"k": "save", "v": int(m[1])})
    elif m := re.search(r"\+(\d) bonus to saving throws", s):
        add({"k": "save", "v": int(m[1])})
    if m := re.search(r"\+(\d) bonus to (?:spell attack rolls|the spell attack)", s):
        add({"k": "attack", "v": int(m[1]), "when": "spell"})
    if m := re.search(r"[Yy]our (\w+)(?: score)? (?:is|becomes|changes to) (\d\d)\b", s):
        if m[1] in _AB:
            add({"k": "score", "ability": _AB[m[1]], "v": int(m[2])})
    if (m := re.search(r"[Yy]our (\w+)(?: score)? increases by (\d)", s)) and m[1] in _AB:
        add({"k": "score_up", "ability": _AB[m[1]], "v": int(m[2])})
    if m := re.search(
        rf"(Resistance|Immunity) to ((?:{DAMAGE})(?:(?:, | and |, and )(?:{DAMAGE}))*) damage", s
    ):
        for t in re.findall(DAMAGE, m[2]):
            add({"k": "resist" if m[1] == "Resistance" else "immune", "type": t.lower()})
    if m := re.search(
        rf"Immunity to the ((?:{CONDITIONS})(?:(?:, | and |, and )(?:{CONDITIONS}))*) condition", s
    ):
        for c in re.findall(CONDITIONS, m[1]):
            add({"k": "condition_immune", "name": c.lower()})
    if m := re.search(r"[Yy]our (?:Speed|walking speed) (?:increases by|becomes) (\d+)", s):
        add({"k": "speed", "v": int(m[1])})
    if re.search(r"[Yy]our Speed is doubled|double your Speed", s):
        add({"k": "speed_mult", "v": 2})
    if m := re.search(r"Fly Speed (?:of (\d+) feet|equal to your)", s):
        add({"k": "fly", "v": int(m[1] or 30)})
    if m := re.search(r"Advantage on (\w+) \((\w[\w ]*)\) checks", s):
        add({"k": "adv", "on": f"check:{m[2].lower().replace(' ', '-')}"})
    if re.search(r"Advantage on (?:all )?saving throws against spells", s):
        add({"k": "adv", "on": "save_vs:magic"})
    if re.search(
        r"Disadvantage on (?:all )?attack rolls against you|"
        r"attack rolls against you have Disadvantage",
        s,
    ):
        add({"k": "dis_vs"})
    if re.search(r"Critical Hit (?:against you )?becomes a normal hit", s):
        add({"k": "no_crit"})
    if m := re.search(r"Darkvision (?:with a range of|out to a range of) (\d+) feet", s):
        add({"k": "sense", "name": "darkvision", "v": int(m[1])})
    if it.category == "Weapon" and re.search(r"\bhits?\b|deals?", s):
        if m := re.search(rf"extra (\d+d\d+) ({DAMAGE}) damage", s):
            when = re.search(r"hit an? ([A-Z]\w+)|against an? ([A-Z]\w+)", s)
            kind = (when[1] or when[2]).lower() if when else ""
            it.hit.append({"op": "damage", "dice": m[1], "type": m[2].lower(),
                           **({"kind": kind} if kind and kind != "critical" else {})})  # fmt: skip


@cache
def item(item_id: str) -> Item | None:
    """`longsword-1`-style bonuses are written `weapon-1@longsword`; everything else by its id."""
    base, _, kind = item_id.partition("@")
    m = re.match(
        r"(weapon|armor|ammunition|shield|wand-of-the-war-mage|rod-of-the-pact-keeper)-(\d)$", base
    )
    if m:
        row = next((r for r in rows("magic_items") if r["id"].startswith(f"{m[1]}-1-2")), None)
        if row:
            got = _item(row, int(m[2]))
            got.weapon = kind or got.weapon
            if m[1] == "shield":
                got.mods, got.plus = [{"k": "ac", "v": int(m[2])}], 0
            return got.model_copy(update={"id": item_id, "name": f"{m[1].title()} +{m[2]}"})
    row = find("magic_items", base)
    if row is None and (
        heal := re.match(r"potion-of-(?:(greater|superior|supreme)-)?healing$", base)
    ):
        return Item(id=base, name=base.replace("-", " ").title(), category="Potion", one_use=True,
                    use=[{"op": "heal", "dice": _HEALS[heal[1] or "healing"]}])  # fmt: skip
    return _item(row, kind=kind) if row else None


def worn(sheet: dict[str, Any]) -> list[Item]:
    """The items whose gifts a character has now: attuned where they must be."""
    out = []
    for i in sheet.get("items", []):
        it = item(i)
        if it and (not it.attunement or i in sheet.get("attuned", [])):
            out.append(it)
    return out


def score_words(n: str) -> int:
    return number(n)
