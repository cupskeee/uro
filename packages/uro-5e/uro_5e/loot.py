"""What the story gives a character and takes from them (D-156): coins into the purse, a weapon
among the weapons, a potion in the pack, and whatever the rules don't know by its name alone."""

from __future__ import annotations

import copy
import json
import re
from typing import Any

from uro_core.domain.events import NoticedCue
from uro_core.rulesets.base import Cue

from uro_5e import character as ch
from uro_5e.content import slug, table, thing
from uro_5e.items import item

Sheet = dict[str, Any]

CUES = [
    Cue(
        key="gained",
        describes="the character came to have a thing they did not have before: found, bought, "
        "given or taken. `text` is its name in the singular, `count` how many. Not money",
    ),
    Cue(
        key="lost",
        describes="a thing of the character's is gone from them: given away, sold, stolen, broken "
        "or left behind. Not money, and not something they only used",
    ),
    Cue(
        key="earned",
        describes="money came to the character. `text` is the sum with its coin, as told "
        '("12 gold pieces")',
    ),
    Cue(
        key="paid",
        describes="money left the character: spent, given or stolen. `text` is the sum with its "
        'coin, as told ("3 silver")',
    ),
]
# everything the story may move, and so everything taking it back puts back
BOXES = (
    "gold", "coppers", "weapons", "wielded", "armors", "armor", "has_shield", "shield", "items",
    "attuned", "pack", "things", "charges",
)  # fmt: skip
MOST_KINDS, MOST_OF_ONE, NAME = 60, 999, 80
_COIN = {"platinum": 1000, "pp": 1000, "gold": 100, "gp": 100, "electrum": 50, "ep": 50,
         "silver": 10, "sp": 10, "copper": 1, "coppers": 1, "silvers": 10, "golds": 100,
         "cp": 1}  # fmt: skip
_NUMBER = {"a": 1, "an": 1, "one": 1, "single": 1, "two": 2, "couple": 2, "pair": 2, "three": 3,
           "four": 4, "five": 5, "six": 6, "seven": 7, "eight": 8, "nine": 9, "ten": 10,
           "eleven": 11, "twelve": 12, "dozen": 12, "fifteen": 15, "twenty": 20, "thirty": 30,
           "forty": 40, "fifty": 50, "sixty": 60, "hundred": 100, "thousand": 1000}  # fmt: skip
_RARITY = ("common", "uncommon", "rare", "very rare", "legendary", "artifact")


_WITH_COIN = {"piece", "pieces", "coin", "coins", "and", "in", "of", "worth", "total", "plus",
              "the", "about", "some"}  # fmt: skip


def coppers(text: str, count: int | None, *, only: bool = False) -> int:
    """A sum of money in copper pieces: "12 gold and 5 silver". 0 when it states none, or when
    `only` is asked and it names something else too: a gold ring is no gold piece."""
    words = re.findall(r"\d[\d,]*|[a-z]+", text.lower())
    if only and any(
        not (w[0].isdigit() or w in _NUMBER or w in _COIN or w in _WITH_COIN) for w in words
    ):
        return 0
    total, n, seen = 0, None, False
    for w in words:
        if w[0].isdigit():
            n = int(w.replace(",", ""))
        elif w in ("hundred", "thousand") and n is not None:
            n *= _NUMBER[w]
        elif w in _NUMBER and not (w in ("a", "an") and n is not None):
            n = _NUMBER[w]
        elif w in _COIN:
            worth = n if n is not None else (count or 0) if not seen else 0
            total, n, seen = total + worth * _COIN[w], None, True
    if not seen and count and re.search(r"\bcoins?\b", text.lower()):
        return count * 100  # plain coins are gold ones
    return min(total, 10**9)


def purse(sheet: Sheet) -> int:
    return int(sheet.get("gold", 0)) * 100 + int(sheet.get("coppers", 0))


def say_money(n: int) -> str:
    gold, silver, copper = n // 100, n % 100 // 10, n % 10
    some = [f"{k} {w}" for k, w in ((gold, "gold"), (silver, "silver"), (copper, "copper")) if k]
    return " ".join(some) or "nothing"


def _bare(text: str) -> tuple[str, int]:
    """A thing's own name, and how many the words say."""
    words, n = text.split(), 1
    while words:
        w = words[0].lower().strip(",.")
        if w in ("the", "his", "her", "their", "your", "my", "of", "some", "his"):
            words = words[1:]
        elif w.isdigit() or w in _NUMBER:
            if len(words) == 1:
                break
            n, words = int(w) if w.isdigit() else _NUMBER[w], words[1:]
        else:
            break
    return " ".join(words)[:NAME].strip(" .,"), max(1, min(MOST_OF_ONE, n))


def _known(name: str, kinds: str) -> str:
    """The id of a weapon or armour a name ends with: a fine longsword is a longsword."""
    words = slug(name).split("-")
    for i in range(len(words)):
        for end in ("-".join(words[i:]), "-".join(words[i:]).removesuffix("s")):
            for got in (end, f"{end}-armor"):
                if got in table(kinds):
                    return got
    return ""


def _magic(name: str) -> str:
    """The id of a magic item or a potion named outright."""
    words = slug(name)
    for got in (words, words.removesuffix("s"), re.sub(r"^potions-", "potion-", words)):
        if m := re.fullmatch(r"(?:(greater|superior|supreme)-)?healing-potion", got):
            got = "potion-of-" + (f"{m[1]}-" if m[1] else "") + "healing"
        elif m := re.fullmatch(r"(?:spell-)?scroll-of-(.+)|(.+)-(?:spell-)?scroll", got):
            if (spell := m[1] or m[2]) in table("spells"):
                got = f"spell-scroll@{spell}"
        elif m := re.fullmatch(r"(.+)-([123])", got):
            if m[1] in table("weapons"):
                got = f"weapon-{m[2]}@{m[1]}"
        if item(got) is not None:
            return got
    return ""


def _above(item_id: str, level: int) -> str:
    """How rare an item is, when that is rarer than a character of this level usually has."""
    base = item_id.partition("@")[0]
    row = table("magic_items").get(base)
    if row is None and (kind := re.fullmatch(r"(.+)-[123]", base)):  # all three are one entry
        row = next(
            (r for i, r in table("magic_items").items() if i.startswith(f"{kind[1]}-1-")), None
        )
    text = str((row or {}).get("rarity", "")).lower()
    if m := re.search(r"-([123])(?:@|$)", item_id):  # "Uncommon (+1), Rare (+2), or Very Rare (+3)"
        found = re.search(rf"([a-z ]+?) \(\+{m[1]}\)", text)
        text = found[1].removeprefix(" or ") if found else text
    rarity = text.split("(")[0].strip()
    if rarity not in _RARITY:
        return ""
    most = 1 + sum(level >= n for n in (5, 11, 17))
    return rarity if _RARITY.index(rarity) > most else ""


def _one(name: str) -> str:
    """A name to compare by: one torch and two torches are the same thing."""
    return re.sub(r"(?<=[cs]h)es$|(?<=[sx])es$|(?<!s)s$", "", slug(name))


def _plain(sheet: Sheet, name: str, n: int) -> bool:
    things = sheet.setdefault("things", {})
    key = next((k for k in things if _one(k) == _one(name)), "")
    if not key and (len(things) >= MOST_KINDS or not slug(name)):
        return False
    key = key or name
    things[key] = min(MOST_OF_ONE, things.get(key, 0) + n)
    return True


def gain(sheet: Sheet, text: str, count: int | None) -> str:
    """One thing the story gave them, put where it belongs. Says what was done, or nothing."""
    name, n = _bare(text)
    n = count or n
    if not name:
        return ""
    several = f"{n} × " if n > 1 else ""
    full = len(sheet["weapons"]) + len(sheet["items"]) >= ch.MOST_THINGS
    got = _magic(name)
    it = item(got) if got else None
    if it is not None and (rare := _above(got, ch.total_level(sheet))):
        _plain(sheet, name, n)
        return f"{several}{name} (a {rare} thing: kept, and its magic sleeps until later levels)"
    if it is not None and it.one_use:
        sheet["pack"][got] = min(MOST_OF_ONE, sheet["pack"].get(got, 0) + n)
        return f"{several}{it.name}"
    if it is not None and not full and got not in sheet["items"]:
        sheet["items"].append(got)
        ch.carry(sheet, got)
        return it.name + (" (it needs attunement)" if it.attunement else "")
    if (weapon := _known(name, "weapons")) and not full:
        room = max(0, 2 - sheet["weapons"].count(weapon))
        sheet["weapons"] += [weapon] * min(n, room)
        if n > room:
            _plain(sheet, name, n - room)
        return f"{several}{name}"
    if slug(name).endswith("shield"):
        sheet["has_shield"] = True
        sheet["shield"] = bool(sheet.get("shield"))
        return name
    if armor := _known(name, "armor"):
        sheet["armors"] = list(dict.fromkeys([*worn_or_not(sheet), armor]))
        return name
    return f"{several}{name}" if _plain(sheet, name, n) else ""


def worn_or_not(sheet: Sheet) -> list[str]:
    return list(sheet.get("armors", [sheet["armor"]] if sheet.get("armor") else []))


def lose(sheet: Sheet, text: str, count: int | None) -> str:
    """One thing the story took from them, if they had it."""
    name, n = _bare(text)
    n = count or n
    want = _one(name)
    things = sheet.get("things", {})
    for box in (things, sheet["pack"]):
        for key, have in list(box.items()):
            if have > 0 and (_one(key) == want or key == _magic(name)):
                box[key] = max(0, have - n)
                if box is things and not box[key]:
                    del box[key]
                return name
    got = _magic(name)
    if got in sheet["items"]:
        sheet["items"].remove(got)
        sheet["attuned"] = [x for x in sheet["attuned"] if x != got]
        return name
    weapon = _known(name, "weapons")
    if weapon in sheet["weapons"]:
        sheet["weapons"].remove(weapon)
        if sheet["wielded"] not in sheet["weapons"]:
            sheet["wielded"] = sheet["weapons"][0] if sheet["weapons"] else "unarmed"
        return name
    if slug(name).endswith("shield") and sheet.get("has_shield", sheet.get("shield")):
        sheet["has_shield"] = sheet["shield"] = False
        return name
    armor = _known(name, "armor")
    if armor in worn_or_not(sheet):
        sheet["armors"] = [a for a in worn_or_not(sheet) if a != armor]
        if sheet["armor"] == armor:
            sheet["armor"] = None
        return name
    return ""


def _boxes(sheet: Sheet) -> dict[str, Any]:
    return {k: copy.deepcopy(sheet[k]) for k in BOXES if k in sheet}


def _mark(sheet: Sheet) -> str:
    return json.dumps(_boxes(sheet), sort_keys=True)


def told(sheet: Sheet, cues: list[NoticedCue]) -> Sheet | None:
    """The sheet after what a turn's telling gave and took, with what it takes to put it back."""
    if not sheet.get("classes") or sheet.get("dead"):
        return None
    new = copy.deepcopy(sheet)
    used = new.pop("just_used", "")  # told as gone, and paid for already
    before, said = _boxes(new), []
    for c in cues:
        money = coppers(c.text, c.count, only=c.key in ("gained", "lost"))
        if c.key in ("earned", "gained") and money:
            new["gold"], new["coppers"] = divmod(purse(new) + money, 100)
            said.append(f"gained {say_money(money)}")
        elif c.key in ("paid", "lost") and money:
            money = min(money, purse(new))
            new["gold"], new["coppers"] = divmod(purse(new) - money, 100)
            said.append(f"paid {say_money(money)}")
        elif c.key == "gained" and (what := gain(new, c.text, c.count)):
            said.append(f"gained {what}")
        elif c.key == "lost" and not (used and thing(used) == _magic(_bare(c.text)[0])):
            if what := lose(new, c.text, c.count):
                said.append(f"lost {what}")
    if said:
        new["found"] = {"said": said, "before": before, "after": _mark(new)}
    return new if new != sheet else None


def can_undo(sheet: Sheet) -> bool:
    """Whether the last thing the story moved can still be put back: nothing has moved since."""
    return bool(sheet.get("found")) and sheet["found"]["after"] == _mark(sheet)


def undo(sheet: Sheet) -> Sheet:
    before = sheet.pop("found")["before"]
    for k in BOXES:
        if k in before:
            sheet[k] = before[k]
        else:
            sheet.pop(k, None)
    return sheet
