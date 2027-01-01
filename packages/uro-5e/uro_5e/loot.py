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
           "eleven": 11, "twelve": 12, "thirteen": 13, "fourteen": 14, "fifteen": 15, "sixteen": 16,
           "seventeen": 17, "eighteen": 18, "nineteen": 19, "twenty": 20, "thirty": 30,
           "forty": 40, "fifty": 50, "sixty": 60, "seventy": 70, "eighty": 80, "ninety": 90,
           "dozen": 12, "hundred": 100, "thousand": 1000}  # fmt: skip
_TENS = re.compile(r"\b(twenty|thirty|forty|fifty|sixty|seventy|eighty|ninety)-(?=[a-z])")
_RARITY = ("common", "uncommon", "rare", "very rare", "legendary", "artifact")


_WITH_COIN = {"piece", "pieces", "coin", "coins", "and", "in", "of", "worth", "total", "plus",
              "the", "about", "some"}  # fmt: skip
# what money comes in: "a purse of 30 gold" is 30 gold, and "a purse of gold" a purse
_HOLDS = {"purse", "pouch", "bag", "sack", "chest", "box", "handful", "stack", "pile", "small",
          "heavy", "with", "containing", "holding", "full"}  # fmt: skip


def _number(words: list[str]) -> tuple[float | None, int]:
    """The number some words begin with, and how many of them say it: "a hundred and fifty"."""
    whole, part, used, last = 0.0, 0.0, 0, ""
    for i, w in enumerate(words):
        if w == "and" and last in ("hundred", "thousand"):
            after = words[i + 1] if i + 1 < len(words) else ""
            if after in _NUMBER and after not in ("a", "an"):
                continue
            break
        if re.fullmatch(r"\d[\d,]*(\.\d+)?", w):
            if last:
                break
            part = float(w.replace(",", ""))
        elif w not in _NUMBER:
            break
        elif w in ("hundred", "dozen"):
            part = (part or 1) * _NUMBER[w]
        elif w == "thousand":
            whole, part = whole + (part or 1) * 1000, 0.0
        elif last in ("a", "an") and w in ("couple", "pair", "single"):
            part = _NUMBER[w]
        elif not last or last in ("hundred", "thousand"):
            part += _NUMBER[w]
        elif last in _NUMBER and 20 <= _NUMBER[last] < 100 and _NUMBER[w] < 10:
            part += _NUMBER[w]  # twenty-five
        else:
            break
        last, used = w, i + 1
    return (whole + part if used else None), used


def coppers(text: str, count: int | None, *, only: bool = False) -> int:
    """A sum of money in copper pieces: "12 gold and 5 silver". 0 when it states none, or when
    `only` is asked and it names something else too: a gold ring is no gold piece."""
    low = _TENS.sub(r"\1 ", text.lower())
    words = re.findall(r"\d[\d,]*(?:\.\d+)?|[a-z]+", low)
    if only and any(
        not (w[0].isdigit() or w in _NUMBER or w in _COIN or w in _WITH_COIN or w in _HOLDS)
        for w in words
    ):
        return 0
    held = bool(_HOLDS & set(words))
    total, n, seen, i = 0.0, None, False, 0
    while i < len(words):
        got, used = _number(words[i:])
        if used:
            n, i = got, i + used
            continue
        w, i = words[i], i + 1
        if w in _HOLDS:
            n = None  # "a purse" is no "a gold"
        elif w == "worth" and seen:
            break  # said again in another coin
        elif w in _COIN:
            worth = n if n is not None else (count or 0) if not seen and not held else 0
            total, n, seen = total + worth * _COIN[w], None, True
    if not seen and count and not held and re.search(r"\bcoins?\b", low):
        return count * 100  # plain coins are gold ones
    return int(min(round(total), 10**9))


def purse(sheet: Sheet) -> int:
    return int(sheet.get("gold", 0)) * 100 + int(sheet.get("coppers", 0))


def say_money(n: int) -> str:
    gold, silver, copper = n // 100, n % 100 // 10, n % 10
    some = [f"{k} {w}" for k, w in ((gold, "gold"), (silver, "silver"), (copper, "copper")) if k]
    return " ".join(some) or "nothing"


def _bare(text: str) -> tuple[str, int]:
    """A thing's own name, and how many the words say."""
    words, n = _TENS.sub(r"\1 ", text).split(), 1
    while words:
        low = [w.lower().strip(",.") for w in words]
        got, used = _number(low)
        if low[0] in ("the", "his", "her", "their", "your", "my", "of", "some"):
            words = words[1:]
        elif got is not None and used < len(words):
            n, words = int(got), words[used:]
        else:
            break
    return " ".join(words)[:NAME].strip(" .,"), max(1, min(MOST_OF_ONE, n))


# words before a name that make it something else: a painting of a longsword, a broken dagger
_NOT_ONE = {"of", "in", "on", "with", "for", "from", "like", "broken", "shattered", "snapped",
            "ruined", "toy", "model", "painted", "carved"}  # fmt: skip
_SETS = {"suit", "set", "pair", "bundle", "brace", "case"}  # ... and these, "of", don't
_ARMOR_WORDS = {"armor", "suit", "mail"}


def _ends(name: str) -> list[str]:
    """What a name may be by its last words, the longest first: a fine longsword is a longsword."""
    words = slug(name.lower().replace("armour", "armor")).split("-")
    out = []
    for i in range(len(words)):
        before = words[:i]
        if len(before) > 1 and before[-1] == "of" and before[-2] in _SETS:
            before = before[:-2]
        if not _NOT_ONE & set(before):
            end = "-".join(words[i:])
            out += [end, end.removesuffix("s")]
    return out


def _known(name: str, kinds: str) -> str:
    """The id of a weapon or armour a name ends with. A word for what armour is made of is armour
    only when it is said to be: a silver plate is for eating from."""
    shelf = table(kinds)
    sure = _ARMOR_WORDS & set(slug(name.lower().replace("armour", "armor")).split("-"))
    for end in _ends(name):
        if end in shelf and end != "shield":
            return end
        full = f"{end}-armor"
        if full in shelf and (sure or end in ("half-plate", "studded-leather")):
            return full
    return ""


def _is_shield(name: str) -> bool:
    return "shield" in _ends(name)


_PLUS = re.compile(r"^(?:(.+?) ?\+ ?([123])|\+ ?([123]) (.+))$")


def _magic(name: str) -> str:
    """The id of a magic item or a potion a thing is, by its name."""
    if m := _PLUS.match(name.strip()):
        what, n = m[1] or m[4], m[2] or m[3]
        if _is_shield(what):
            return f"shield-{n}"
        if weapon := _known(what, "weapons"):
            return f"weapon-{n}@{weapon}"
        if armor := _known(what, "armor"):
            return f"armor-{n}@{armor}"
    words = slug(name)
    for got in (words, words.removesuffix("s"), re.sub(r"ies$", "y", words),
                re.sub(r"^potions-", "potion-", words)):  # fmt: skip
        if m := re.fullmatch(r"(?:(greater|superior|supreme)-)?healing-potion", got):
            got = "potion-of-" + (f"{m[1]}-" if m[1] else "") + "healing"
        elif m := re.fullmatch(r"(?:spell-)?scroll-of-(.+)|(.+)-(?:spell-)?scroll", got):
            if (spell := m[1] or m[2]) in table("spells"):
                got = f"spell-scroll@{spell}"
        if item(got) is not None:
            return got
    # "a flame tongue longsword", "an old cloak of protection": a magic name of two words or more
    parts = words.split("-")
    for size in range(len(parts) - 1, 1, -1):
        for i in range(len(parts) - size + 1):
            got = "-".join(parts[i : i + size])
            if got in table("magic_items") and item(got) and not _NOT_ONE & set(parts[:i]):
                return got
    return ""


def _pluses(name: str) -> bool:
    return bool(_PLUS.match(name.strip()))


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
    s = re.sub(r"(?<=[b-df-hj-np-tv-z])ies$", "y", slug(name))
    return re.sub(r"(?<=[cs]h)es$|(?<=[sx])es$|(?<!s)s$", "", s)


def _plain(sheet: Sheet, name: str, n: int) -> bool:
    things = sheet.setdefault("things", {})
    key = next((k for k in things if _one(k) == _one(name)), "")
    if not key and (len(things) >= MOST_KINDS or not slug(name)):
        return False
    key = key or name
    things[key] = min(MOST_OF_ONE, things.get(key, 0) + n)
    return True


def _arm(sheet: Sheet, weapon: str, n: int) -> int:
    """Puts up to `n` of a weapon among theirs, two of a kind at most; how many went."""
    went = min(n, max(0, 2 - sheet["weapons"].count(weapon)))
    sheet["weapons"] += [weapon] * went
    return went


def gain(sheet: Sheet, text: str, count: int | None) -> str:
    """One thing the story gave them, put where it belongs. Says what was done, or nothing."""
    name, n = _bare(text)
    inside = {int(d) for d in re.findall(r"\d+", name)[:9]}
    n = count if count and count not in inside else n  # "a map of 30 islands" is one map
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
    if it is not None:
        if full or got in sheet["items"]:
            return f"{several}{name}" if _plain(sheet, name, n) else ""
        sheet["items"].append(got)
        # the weapon, armour or shield it is, to wield or wear
        if weapon := got.partition("@")[2] or _known(name, "weapons"):
            if weapon in table("weapons"):
                _arm(sheet, weapon, 1)
            elif weapon in table("armor"):
                sheet["armors"] = list(dict.fromkeys([*worn_or_not(sheet), weapon]))
        elif got.startswith("shield-"):
            sheet["has_shield"], sheet["shield"] = True, bool(sheet.get("shield"))
        said = name if _pluses(name) else it.name
        return said + (" (it needs attunement)" if it.attunement else "")
    if _pluses(name):  # a bonus the rules can't place: kept by name, and not as a common one
        return f"{several}{name}" if _plain(sheet, name, n) else ""
    if (weapon := _known(name, "weapons")) and not full:
        if left := n - _arm(sheet, weapon, n):
            _plain(sheet, name, left)
        return f"{several}{name}"
    if _is_shield(name):
        sheet["has_shield"] = True
        sheet["shield"] = bool(sheet.get("shield"))
        return name
    if armor := _known(name, "armor"):
        sheet["armors"] = list(dict.fromkeys([*worn_or_not(sheet), armor]))
        return name
    return f"{several}{name}" if _plain(sheet, name, n) else ""


def wake(sheet: Sheet) -> Sheet:
    """Magic kept by name until its owner had the level for it (`gain`), now theirs to use."""
    for name, n in list(sheet.get("things", {}).items()):
        got = _magic(name)
        if not got or _above(got, ch.total_level(sheet)) or got in sheet["items"]:
            continue
        before = copy.deepcopy(sheet["things"])
        del sheet["things"][name]
        if not gain(sheet, name, n):
            sheet["things"] = before
    return sheet


def worn_or_not(sheet: Sheet) -> list[str]:
    return list(sheet.get("armors", [sheet["armor"]] if sheet.get("armor") else []))


def _disarm(sheet: Sheet, weapon: str) -> bool:
    if weapon not in sheet["weapons"]:
        return False
    sheet["weapons"].remove(weapon)
    if sheet["wielded"] not in sheet["weapons"]:
        sheet["wielded"] = sheet["weapons"][0] if sheet["weapons"] else "unarmed"
    return True


def _strip(sheet: Sheet, armor: str) -> bool:
    if armor not in worn_or_not(sheet):
        return False
    sheet["armors"] = [a for a in worn_or_not(sheet) if a != armor]
    if sheet["armor"] == armor:
        sheet["armor"] = None
    return True


def _part(sheet: Sheet, name: str, got: str) -> None:
    """A lasting magic item goes, and the weapon, armour or shield it was goes with it."""
    sheet["items"].remove(got)
    sheet["attuned"] = [x for x in sheet["attuned"] if x != got]
    kind = got.partition("@")[2] or _known(name, "weapons")
    if got.startswith("shield-"):
        sheet["has_shield"] = sheet["shield"] = False
    elif kind and not _disarm(sheet, kind):
        _strip(sheet, kind)


def lose(sheet: Sheet, text: str, count: int | None) -> str:
    """One thing the story took from them, or as many as it says, if they had it."""
    name, n = _bare(text)
    n = left = count or n
    want, got = _one(name), _magic(name)
    things = sheet.get("things", {})
    for box in (things, sheet["pack"]):
        for key, have in list(box.items()):
            if have > 0 and left > 0 and (_one(key) == want or key == got):
                took = min(have, left)
                box[key], left = have - took, left - took
                if box is things and not box[key]:
                    del box[key]
    if left > 0 and got in sheet["items"]:
        _part(sheet, name, got)
        return name
    if got or _pluses(name):  # magic they don't have: never its common twin instead
        return name if left < n else ""
    weapon = _known(name, "weapons")
    while left > 0 and weapon and weapon in sheet["weapons"]:
        # the last of its kind may be a magic one, called by its plain name
        own = next((i for i in sheet["items"] if i.endswith(f"@{weapon}")), "")
        if own and sheet["weapons"].count(weapon) == 1:
            _part(sheet, name, own)
        else:
            _disarm(sheet, weapon)
        left -= 1
    if left == n and _is_shield(name) and sheet.get("has_shield", sheet.get("shield")):
        sheet["has_shield"] = sheet["shield"] = False
        left -= 1
    if left == n and (armor := _known(name, "armor")) and _strip(sheet, armor):
        left -= 1
    return name if left < n else ""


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
    made = set(new.pop("just_made", []))  # told as come by, and in the pack already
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
        elif c.key == "gained":
            if _magic(_bare(c.text)[0]) not in made and (what := gain(new, c.text, c.count)):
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
