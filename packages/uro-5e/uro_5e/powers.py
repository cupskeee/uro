"""What a character uses outside a fight when a player only names it (D-153): a spell, something
carried, or a feature of their own, found in a few words written by whoever planned the turn."""

from __future__ import annotations

import re
from typing import Any, NamedTuple

from uro_5e import character as ch
from uro_5e.content import slug, table
from uro_5e.items import item

# the features that mean something with nobody to fight; the rest wait for a fight
PEACEFUL = {
    "second-wind", "lay-on-hands", "bardic-inspiration", "innate-sorcery", "wild-shape",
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
}  # fmt: skip
_DULL = {"of", "the", "a", "an", "my", "to", "and", "on", "with", "some", "from", "for", "i"}
_ORDINAL = re.compile(r"\b(?:level|lvl|slot) ?(\d)\b|\b(\d)(?:st|nd|rd|th)?[ -](?:level|slot)\b")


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
    # "my healing potion", carrying a greater one: what is said is part of the name
    asked = {w for w in said if w in {"potion", "scroll", "wand", "staff", "healing"}}
    some = [
        i for i in carried(sheet) if asked and asked <= {w for n in _names(i) for w in _words(n)}
    ]
    if some and (best is None or "scroll" not in asked):
        plain = min(some, key=lambda i: (len(_words(i)), i))
        it = item(plain)
        return Named("item", plain, it.name if it else plain)
    return best[3] if best else None


def level_said(context: str) -> int:
    """The slot a player asks for ("at level 3", "with a 3rd-level slot"), 0 when none."""
    m = _ORDINAL.search(context.lower())
    return int(m[1] or m[2]) if m else 0
