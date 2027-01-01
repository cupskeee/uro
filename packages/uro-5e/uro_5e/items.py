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
from uro_5e.content import find, rows, slug, table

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
    levels: dict[str, int] = Field(default_factory=dict)  # a spell it casts above its own level
    most: int = 0  # the charges one casting may take, each past the first a level higher
    regain: str = ""  # what comes back at dawn: "all", dice, or nothing
    dc: int = 0  # 0: the bearer's own
    to_hit: int = 0
    one_use: bool = False
    damage: int = 0  # added to damage alone, whatever carries it (Bracers of Archery)
    attack: dict[str, Any] = Field(default_factory=dict)  # what it changes of its weapon's attack
    # switched on or set off: {cost: bonus|action|free, rounds, mods, hit} or {cost, act}, on `foe`s
    active: dict[str, Any] = Field(default_factory=dict)
    use: list[dict[str, Any]] = Field(default_factory=list)
    save: dict[str, Any] = Field(default_factory=dict)  # a save its use asks for: {ability, dc}
    fail: list[dict[str, Any]] = Field(default_factory=list)
    text: str = ""

    @property
    def mechanical(self) -> bool:
        return bool(
            self.mods or self.plus or self.hit or self.spells or self.use or self.active
            or self.damage
        )  # fmt: skip

    def suits(self, weapon_id: str) -> bool:
        """Whether its gifts go with this weapon ("Any Melee Weapon", "Longbow or Shortbow")."""
        row = table("weapons").get(weapon_id)
        if not self.weapon or row is None:
            return False
        if self.weapon.startswith("any"):
            return "melee" not in self.weapon or "Melee" in row["group"]
        return weapon_id in [slug(w) for w in re.split(r",? or |, ", self.weapon)]


def _item(row: dict[str, Any], plus: int = 0, kind: str = "") -> Item:
    text = clean(" ".join(row["text"]))
    it = Item(id=row["id"], name=row["name"], category=row["category"],
              attunement=row["attunement"], text=text, plus=plus)  # fmt: skip
    if row["category"] == "Weapon":
        it.weapon = row["detail"].lower() or "any"
    if row["category"] == "Armor":
        it.armor = row["detail"].lower() or "any"
    if "magic Quarterstaff" in text:
        it.weapon = "quarterstaff"
    for s in re.split(r"(?<=\.)\s+", text):
        if row["category"] == "Potion" or not _SWITCHED.search(s):
            _steady(it, s)
    _charges(it, text)
    _casts(it, text)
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
        if it.one_use:
            it.use, it.mods = [_boon(600, *it.mods)], []
    if hand := by_hand(it, kind):
        return it.model_copy(update=hand)
    return it


# what an item gives only when it is set going, or only for a while, isn't a steady gift
_SWITCHED = re.compile(
    r"(?:Magic|Bonus) action|\bexpend|for \d+ (?:minute|hour)|\buntil\b|^If you do|^During this|"
    r"^In an area|^While (?:the \w+ is ablaze|that property)",
)


def _boon(rounds: int, *mods: Mod) -> dict[str, Any]:
    return {"op": "mod", "mods": list(mods), "until": {"kind": "rounds", "rounds": rounds}}


def _resist(*types: str, k: str = "resist") -> list[Mod]:
    return [{"k": k, "type": t} for t in types]


_BPS = ("bludgeoning", "piercing", "slashing")
_IOUN: dict[str, Mod] = {
    "strength": {"k": "score_up", "ability": "str", "v": 2},
    "agility": {"k": "score_up", "ability": "dex", "v": 2},
    "fortitude": {"k": "score_up", "ability": "con", "v": 2},
    "intellect": {"k": "score_up", "ability": "int", "v": 2},
    "insight": {"k": "score_up", "ability": "wis", "v": 2},
    "leadership": {"k": "score_up", "ability": "cha", "v": 2},
    "protection": {"k": "ac", "v": 1},
}


def _extra(dice: str, kind: str, **more: Any) -> dict[str, Any]:
    return {"op": "damage", "dice": dice, "type": kind, **more}


def by_hand(it: Item, kind: str) -> dict[str, Any]:
    """Items whose words no pattern tells apart: switched on, of a chosen kind (`ring@cold`), only
    on a 20, only when thrown. Dice and numbers are the text's own (`tests/test_items.py`)."""
    chosen = kind if kind in (*_BPS, "acid", "cold", "fire", "force", "lightning", "necrotic",
                              "poison", "psychic", "radiant", "thunder") else "fire"  # fmt: skip
    if it.id == "ring-of-elemental-command":
        return _plane(kind if kind in _PLANES else "air")
    undead = {"kinds": ["fiend", "undead"]}
    once = {"charges": 1, "regain": "all"}
    fixed: dict[str, dict[str, Any]] = {
        "ioun-stone": {"mods": [_IOUN[kind]] if kind in _IOUN else []},
        "ring-of-resistance": {"mods": _resist(chosen)},
        "armor-of-resistance": {"mods": _resist(chosen)},
        "dragon-scale-mail": {"mods": _resist(chosen)},
        "potion-of-resistance": {"use": [_boon(600, *_resist(chosen))]},
        "potion-of-invulnerability": {"use": [_boon(10, *_resist("all"))]},
        "potion-of-poison": {
            "use": [_extra("4d6", "poison")],
            "save": {"ability": "con", "dc": 13},
            "fail": [
                {
                    "op": "condition",
                    "name": "poisoned",
                    "until": {"kind": "rounds", "rounds": 600},
                }
            ],
        },
        "rod-of-alertness": {
            "mods": [{"k": "adv", "on": "check:perception"}, {"k": "adv", "on": "initiative"}],
            "active": {
                "cost": "action",
                "rounds": 100,
                "mods": [{"k": "ac", "v": 1}, {"k": "save", "v": 1}],
            },
            **once,
        },
        "potion-of-heroism": {"use": [{"op": "temp", "dice": "10"}]},
        "potion-of-vitality": {"use": [{"op": "cure", "names": ["poisoned"]}, {"op": "rested"}]},
        "elixir-of-health": {
            "use": [{"op": "cure", "names": ["blinded", "deafened", "paralyzed", "poisoned"]}]
        },
        "armor-of-invulnerability": {
            "mods": _resist(*_BPS),
            "active": {"cost": "action", "rounds": 100, "mods": _resist(*_BPS, k="immune")},
            **once,
        },
        "boots-of-speed": {
            "active": {"cost": "bonus", "rounds": 100, "mods": [{"k": "speed_mult", "v": 2}]},
            **once,
        },
        "boots-of-striding-and-springing": {"mods": []},
        "robe-of-scintillating-colors": {"mods": [], "spells": {}},
        "winged-boots": {
            "active": {"cost": "action", "rounds": 600, "mods": [{"k": "fly", "v": 30}]},
        },
        "broom-of-flying": {
            "mods": [],
            "active": {"cost": "action", "rounds": 14400, "mods": [{"k": "fly", "v": 50}]},
        },
        "ring-of-invisibility": {
            "active": {"cost": "action", "rounds": 14400, "conditions": ["invisible"]},
        },
        "animated-shield": {
            "active": {"cost": "bonus", "rounds": 10, "mods": [{"k": "ac", "v": 2}]},
        },
        "flame-tongue": {
            "hit": [],
            "active": {
                "cost": "bonus",
                "rounds": 14400,
                "mods": [{"k": "extra", "dice": "2d6", "type": "fire", "when": "weapon"}],
            },
        },
        "oathbow": {
            "hit": [],
            "active": {
                "cost": "free",
                "foe": True,
                "rounds": 14400,
                "mods": [
                    {"k": "extra_from_source", "dice": "3d6", "type": "piercing"},
                    {"k": "adv_vs", "by": "me"},
                ],
            },
            **once,
        },
        "periapt-of-health": {
            "mods": [{"k": "adv", "on": "save_vs:poisoned"}],
            "active": {"cost": "action", "ops": [{"op": "heal", "dice": "2d4+2"}]},
            **once,
        },
        "wand-of-paralysis": {
            "active": {
                "cost": "action",
                "foe": True,
                "act": {
                    "target": {"range": 60, "count": 1},
                    "save": {"ability": "con", "dc": 15},
                    "fail": [
                        {
                            "op": "condition",
                            "name": "paralyzed",
                            "save_ends": "each",
                            "until": {"kind": "rounds", "rounds": 10},
                        }
                    ],
                },
            },
        },
        "necklace-of-fireballs": {"spells": {"fireball": 1}, "charges": 6, "most": 6, "dc": 15},
        "defender": {"mods": []},
        "dwarven-thrower": {
            "hit": [_extra("1d8", "force", thrown=True)],
            "attack": {"kind": "both", "range": 20, "long": 60},
        },
        "mace-of-disruption": {"hit": [_extra("2d6", "radiant", **undead)]},
        "holy-avenger": {"hit": [_extra("2d10", "radiant", **undead)]},
        "vicious-weapon": {"hit": [_extra("2d6", "same")]},
        "sword-of-life-stealing": {"hit": [_extra("15", "necrotic", on_crit=True)]},
        "vorpal-sword": {"mods": [], "hit": [_extra("30", "slashing", on_crit=True)]},
        "bracers-of-archery": {"weapon": "longbow or shortbow", "damage": 2},
        "ring-of-free-action": {
            "mods": [
                {"k": "free_move"},
                {"k": "condition_immune", "name": "paralyzed"},
                {"k": "condition_immune", "name": "restrained"},
            ]
        },
        "periapt-of-wound-closure": {"mods": [{"k": "death_floor", "v": 10}]},
        "stone-of-good-luck-luckstone": {"mods": [{"k": "check", "v": 1}, {"k": "save", "v": 1}]},
    }
    if it.id == "spell-scroll":
        return _scroll(kind)
    return fixed.get(it.id, {})


# a Ring of Elemental Command is linked to one plane: its gift, and its spells with their charges
_PLANES: dict[str, tuple[list[Mod], dict[str, int]]] = {
    "air": (
        [{"k": "resist", "type": "lightning"}, {"k": "fly", "v": 30}],
        {"chain-lightning": 3, "feather-fall": 0, "gust-of-wind": 2, "wind-wall": 1},
    ),
    "earth": (
        [{"k": "resist", "type": "acid"}],
        {"earthquake": 5, "stone-shape": 2, "stoneskin": 3, "wall-of-stone": 3},
    ),
    "fire": (
        [{"k": "immune", "type": "fire"}],
        {"burning-hands": 1, "fireball": 2, "fire-storm": 4, "wall-of-fire": 3},
    ),
    "water": (
        [],
        {"create-or-destroy-water": 1, "ice-storm": 2, "tsunami": 5, "wall-of-ice": 3,
         "water-walk": 2},
    ),
}  # fmt: skip


def _plane(name: str) -> dict[str, Any]:
    gifts, spells = _PLANES[name]
    bane = [{"k": "dis_vs", "kinds": ["elemental"]}, {"k": "adv_vs_kind", "kind": "elemental"}]
    return {
        "name": f"Ring of Elemental Command ({name})", "mods": [*bane, *gifts], "spells": spells,
        "charges": 5, "regain": "1d4+1", "dc": 18, "levels": {},
    }  # fmt: skip


def _scroll(spell_id: str) -> dict[str, Any]:
    """A Spell Scroll of one spell: its save DC and attack bonus go by the spell's level."""
    row = table("spells").get(spell_id)
    if row is None:
        return {}
    dc, hit = {0: (13, 5), 1: (13, 5), 2: (13, 5), 3: (15, 7), 4: (15, 7), 5: (17, 9), 6: (17, 9),
               7: (18, 10), 8: (18, 10), 9: (19, 11)}[row["level"]]  # fmt: skip
    return {"name": f"Scroll of {row['name']}", "one_use": True, "spells": {spell_id: 0},
            "dc": dc, "to_hit": hit}  # fmt: skip


_YOURS = re.compile(r"\b[Yy]ou (?:also )?(?:have|gain|are)\b|^When you drink")


def _charges(it: Item, text: str) -> None:
    if m := re.search(
        r"(?:has|have|starts with) (\d+)(?: \(\d+d\d+[^)]*\))? charges|of its (\d+) charges", text
    ):
        it.charges = int(m[1] or m[2])
    elif it.id == "luck-blade":
        it.charges = 1  # 1d3, and the fewest is the one that is sure
    elif it.id == "robe-of-stars":
        it.charges, it.regain = 6, "1d6"
        return
    back = re.search(r"regains? (all|\d+d\d+(?: \+ \d+)?|\d+) (?:of its )?expended charge", text)
    it.regain = back[1].replace(" ", "") if back else ""
    if m := re.search(r"save DC (?:of )?(\d+)", text):
        it.dc = int(m[1])
    if m := re.search(r"\(\+(\d+) to hit\)", text):
        it.to_hit = int(m[1])


def _casts(it: Item, text: str) -> None:
    """The spells an item lets its bearer cast, and the charges each takes. Only what the text says
    *you* cast: a spell named for any other reason (one it wards off, say) isn't a gift."""
    if "1d100" in text or it.id == "helm-of-brilliance":
        return  # rolled on a table, or paid in gems nobody counts: told, not chosen
    text = text.replace("Pass without Trace", "Pass Without Trace")
    names = _spell_names()
    if "Cost" in text and "Spell" in text:
        for m in re.finditer(rf"({names})(?: \(([^)]*)\))?(\d)(?!\d)", text):
            sid = slug(m[1])
            it.spells[sid] = int(m[3])
            if lv := re.search(r"level (\d) version", m[2] or ""):
                it.levels[sid] = int(lv[1])
    for s in re.split(r"(?<=\.)\s+", text):
        drunk = re.search(r"effects? of (.*)", s) if it.category == "Potion" else None
        cast = drunk or re.search(r"\b[Yy]ou (?!can’t)(?:[^.]*? )?cast (.*)", s)
        if not cast:
            continue
        spent = re.search(r"expend (?:(\d)|no more than (\d)|1 or more)", s[: cast.start(1)])
        for x in re.finditer(rf"\b({names})\b(?: \(expends (\d) charges?\))?", cast[1]):
            sid = slug(x[1])
            it.spells.setdefault(sid, int(x[2] or (spent and spent[1]) or (1 if spent else 0)))
            if lv := re.search(rf"level (\d) version of (?:the )?{re.escape(x[1])}", s):
                it.levels[sid] = int(lv[1])
        if spent and (spent[2] or not spent[1]):
            it.most = int(spent[2] or it.charges)
    if it.id == "robe-of-stars":
        it.spells = {"magic-missile": 1}
    if it.spells and not it.charges and not any(it.spells.values()):
        once = re.search(r"again until (?:the next |it |you )|daily at d|for the first time", text)
        if once:  # once a day, or once ever
            it.charges, it.spells = 1, dict.fromkeys(it.spells, 1)
            it.regain = "" if "first time" in once[0] else "all"


@cache
def _spell_names() -> str:
    return "|".join(re.escape(n) for n in sorted((r["name"] for r in rows("spells")), key=len,
                                                 reverse=True))  # fmt: skip


def _steady(it: Item, s: str) -> None:
    """One sentence's lasting gift, if it states one."""
    add = it.mods.append
    if m := re.search(r"\+(\d) bonus to attack (?:rolls )?and damage rolls", s):
        it.plus = max(it.plus, int(m[1]))
    elif m := re.search(
        r"\+(\d) bonus to (?:AC|Armor Class)"
        r"(?:(?:, and|,| and) (?:saving throws|spell attack rolls))*",
        s,
    ):
        if it.category == "Armor" and "Shield" not in it.name:
            it.plus = max(it.plus, int(m[1]))
        else:
            only = {"ranged": True} if "against ranged attack" in s else {}
            only |= {"unarmored": True} if "wearing no armor" in s else {}
            add({"k": "ac", "v": int(m[1]), **only})
        if "saving throws" in m[0]:
            add({"k": "save", "v": int(m[1])})
        if "spell attack rolls" in m[0]:
            add({"k": "attack", "v": int(m[1]), "when": "spell"})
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
        for t in re.findall(DAMAGE, m[2]) if _YOURS.search(s[: m.end()]) else []:
            add({"k": "resist" if m[1] == "Resistance" else "immune", "type": t.lower()})
    if m := re.search(
        rf"Immunity to the ((?:{CONDITIONS})(?:(?:, | and |, and )(?:{CONDITIONS}))*) condition", s
    ):
        for c in re.findall(CONDITIONS, m[1]) if _YOURS.search(s[: m.end()]) else []:
            add({"k": "condition_immune", "name": c.lower()})
    if m := re.search(r"[Yy]our (?:Speed|walking speed) increases by (\d+)", s):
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
    if base == "goodberry":
        return Item(id=base, name="Goodberry", category="Food", one_use=True,
                    use=[{"op": "heal", "dice": "1"}])  # fmt: skip
    m = re.match(
        r"(weapon|armor|ammunition|shield|wand-of-the-war-mage|rod-of-the-pact-keeper)-([1-3])$",
        base,
    )
    if m and m[1] == "weapon" and kind and kind not in table("weapons"):
        return None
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


# gone once used, beside the potions: the SRD halves what these are worth without listing them
_USED_UP = {
    "ammunition-1-2-or-3", "ammunition-of-slaying", "bag-of-beans", "bead-of-force",
    "bead-of-nourishment", "candle-of-invocation", "dust-of-disappearance", "dust-of-dryness",
    "dust-of-sneezing-and-choking", "elemental-gem", "manual-of-golems", "marvelous-pigments",
    "necklace-of-fireballs", "sovereign-glue", "universal-solvent",
}  # fmt: skip


def worth(row: dict[str, Any]) -> str:
    """What a magic item is worth, from its rarity ("Magic Item Values by Rarity")."""
    halved = row["category"] == "Potion" or row["id"] in _USED_UP

    def cost(m: re.Match[str]) -> str:
        full = table("prices")[slug(f"Magic Item, {m[0]}")]["cost"]
        gold = re.fullmatch(r"([\d,]+) GP", full)
        return f"{int(gold[1].replace(',', '')) // 2:,} GP" if gold and halved else full

    rarity = re.sub(r" \(Requires Attunement[^)]*\)", "", row["rarity"])
    if rarity == "Rarity Varies":
        return "Varies"
    value = re.sub(r"Common|Uncommon|Very Rare|Rare|Legendary|Artifact", cost, rarity)
    if row["detail"] == "Any Ammunition":
        # "Ten pieces of this ammunition are equivalent in value to a potion of the same rarity"
        ten = " for ten pieces" if "Ten pieces" in " ".join(row["text"]) else ""
        value += f"{ten}, plus the ammunition’s own cost"
    elif row["category"] in ("Armor", "Weapon"):
        value += f", plus the {row['category'].lower()}’s own cost"
    return value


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
