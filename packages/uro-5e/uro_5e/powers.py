"""What a character uses outside a fight when a player only names it (D-153): a spell, something
carried, or a feature of their own, found in a few words written by whoever planned the turn."""

from __future__ import annotations

import re
from collections.abc import Iterable
from functools import cache
from typing import Any, NamedTuple

from uro_5e import character as ch
from uro_5e.content import slug, table
from uro_5e.items import item

# the features that mean something with nobody to fight; the rest wait for a fight
PEACEFUL = {
    "second-wind", "lay-on-hands", "innate-sorcery", "wild-shape",
    "wholeness-of-body", "draconic-flight", "dragon-wings", "large-form", "font-of-magic",
    "spell-to-points", "font-of-inspiration", "wild-resurgence", "divine-spark", "preserve-life",
    "tireless", "divine-intervention", "rage",
}  # fmt: skip
FIGHTING = {
    "action-surge", "cunning-action", "steady-aim", "flurry-of-blows", "martial-arts",
    "patient-defense", "step-of-the-wind", "turn-undead", "abjure-foes", "sacred-weapon",
    "lands-aid", "breath-weapon", "intimidating-presence", "natures-veil", "superior-defense",
    "sneak-attack", "stunning-strike", "divine-smite", "reckless-attack", "extra-attack",
    "adrenaline-rush", "clouds-jaunt",
    "bardic-inspiration",  # its die is rolled in a fight, and nobody's sheet keeps it till then
}  # fmt: skip
_DULL = {"of", "the", "a", "an", "my", "to", "and", "on", "with", "some", "from", "for", "i"}
# "at level 3", "a level 3 slot", "with a 3rd-level slot", "at 3rd level"; not "the 3rd level of the
# tower"
_ORDINAL = re.compile(
    r"\b(?:level|lvl|slot)[ -]?(\d)\b(?! of)"
    r"|\b(\d)(?:st|nd|rd|th)?(?:-level\b|[ -](?:level )?(?:spell )?slot)"
    r"|\b(?:at|as) (?:a )?(\d)(?:st|nd|rd|th)[ -]level\b(?! of)"
)
_HOLDERS = {"potion", "scroll", "wand", "staff"}


class Named(NamedTuple):
    kind: str  # spell | item | use | fight | unknown
    id: str
    name: str


def _words(text: str) -> list[str]:
    """What is left of a name to compare: its telling words, a plural read as one."""
    out = []
    for w in slug(text).split("-"):
        if w and w not in _DULL:
            out.append(w[:-1] if len(w) > 3 and w.endswith("s") and not w.endswith("ss") else w)
    return out


def _found(name: str, said: list[str]) -> int | None:
    """Where in what was said a name stands, its words one after another."""
    want = _words(name)
    for i in range(len(said) - len(want) + 1):
        if want and said[i : i + len(want)] == want:
            return i
    return None


def carried(sheet: dict[str, Any]) -> list[str]:
    """What this character holds that can be used: a potion, a scroll, a wand."""
    out = [i for i, n in sheet.get("pack", {}).items() if n > 0]
    for i in sheet.get("items", []):
        it = item(i)
        if it and (it.active or it.spells):
            out.append(i)
    return out


def _names(item_id: str) -> list[str]:
    """What something carried may be called: a scroll of fireball is also a fireball scroll."""
    it = item(item_id)
    base, _, kind = item_id.partition("@")
    out = [it.name if it else base, base]
    if kind:
        out += [f"scroll {kind}", f"{kind} scroll", f"{base} {kind}"]
    if base.startswith("potion-of-"):
        out.append(f"{base.removeprefix('potion-of-')} potion")
    return out


def named(sheet: dict[str, Any], context: str) -> Named | None:
    """What `context` names: the longest name of something this character has, the first said of two
    as long; else something the rules know and they don't have; else None."""
    said = _words(context)
    best: tuple[int, int, int, Named] | None = None

    def offer(name: str, got: Named, rank: int) -> None:
        nonlocal best
        at = _found(name, said)
        if at is None:
            return
        key = (len(_words(name)), rank, -at)
        if best is None or key > best[:3]:
            best = (*key, got)

    spells = table("spells")
    for i in carried(sheet):
        it = item(i)
        for n in _names(i):
            offer(n, Named("item", i, it.name if it else i), 3)
    for s in ch.castable(sheet):
        offer(spells[s]["name"], Named("spell", s, spells[s]["name"]), 2)
    for key in PEACEFUL:
        offer(key, Named("use", key, key.replace("-", " ").capitalize()), 2)
    for key in FIGHTING:
        offer(key, Named("fight", key, key.replace("-", " ").capitalize()), 1)
    for s, row in spells.items():
        offer(row["name"], Named("unknown", s, row["name"]), 0)
    if best is not None and best[3].kind != "unknown":
        return best[3]
    # "my healing potion", carrying a greater one: what is said is part of the name. Never another
    # kind: a potion of flying they don't have is not the one they do
    some = [] if best else [i for i in carried(sheet) if _may_be(i, said)]
    if some:
        plain = min(some, key=lambda i: (len(_words(i)), i))
        it = item(plain)
        return Named("item", plain, it.name if it else plain)
    return best[3] if best else None


def _may_be(item_id: str, said: list[str]) -> bool:
    """Whether words that name no one thing ("the potion", "a healing potion") may mean this."""
    asked = _HOLDERS & set(said)
    own = {w for n in _names(item_id) for w in _words(n)}
    if not asked or not asked <= own:
        return False
    at = [i for i, w in enumerate(said) if w in asked]
    beside = {said[j] for i in at for j in (i - 1, i + 1) if 0 <= j < len(said)}
    return beside & _kinds() <= own


@cache
def _kinds() -> frozenset[str]:
    """The words that tell one potion, scroll, wand or staff from another."""
    names = (r["name"] for r in (*table("magic_items").values(), *table("spells").values()))
    return frozenset(w for n in names for w in _words(n)) - _HOLDERS


def one_of(context: str, names: dict[str, str]) -> str:
    """The id of the longest of some names that was said, the first of two as long, or ""."""
    said = _words(context)
    hits = [
        (len(_words(n)), -at, i) for i, n in names.items() if (at := _found(n, said)) is not None
    ]
    return max(hits)[2] if hits else ""


def spell_said(context: str, among: Iterable[str] = (), besides: str = "") -> str:
    """A spell named in what was said, other than in the name of the thing it is cast from: one of
    `among` first. Of any other, a single word is a spell only when it is cast ("to heal Tobin" is
    no Heal)."""
    rest = " ".join(_words(context))
    if besides:
        rest = rest.replace(" ".join(_words(besides)), " ")
    spells = {s: r["name"] for s, r in table("spells").items()}
    if got := one_of(rest, {s: spells[s] for s in among}):
        return got
    sure = {
        s: n
        for s, n in spells.items()
        if len(_words(n)) > 1 or _found(f"cast {n}", rest.split()) is not None
    }
    return one_of(rest, sure)


def rest_said(context: str) -> str:
    """Which rest was meant. One nobody can tell is the short one, which costs no day."""
    said = set(slug(context).split("-"))
    if said & {"long", "night", "nights", "overnight", "morning", "dawn", "camp", "tomorrow"}:
        return "long"
    if said & {"short", "brief", "quick", "hour", "breather", "moment", "minute", "minutes", "nap"}:
        return "short"
    return "long" if said & {"sleep", "sleeps", "asleep", "slept", "bed"} else "short"


def level_said(context: str) -> int:
    """The slot a player asks for ("at level 3", "with a 3rd-level slot"), 0 when none."""
    m = _ORDINAL.search(context.lower())
    return int(m[1] or m[2] or m[3]) if m else 0
