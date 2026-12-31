"""What the plugin plays by numbers, and every sentence it leaves to the narrator."""

from __future__ import annotations

import sys

from uro_5e.compile import monster, spell
from uro_5e.content import rows
from uro_5e.items import item


def main() -> None:
    show = "-v" in sys.argv
    acts = [
        (m["name"], a)
        for m in rows("monsters")
        for s in [monster(m["id"])]
        for a in (*s.actions, *s.bonus, *s.reactions, *s.legendary)
    ]
    told = [(n, a) for n, a in acts if a.notes()]
    print(f"stat block actions: {len(acts) - len(told)} of {len(acts)} wholly by numbers")
    if show:
        for name, a in told:
            for note in a.notes():
                print(f"  {name}, {a.name}: {note}")
    spells = [spell(s["id"]) for s in rows("spells")]
    story = [s.name for s in spells if any(o["op"] == "story" for o in s.always)]
    print(f"spells: {len(spells) - len(story)} of {len(spells)} by numbers; the rest are told")
    if show:
        print("  " + ", ".join(story))
    items = [i for m in rows("magic_items") if (i := item(m["id"]))]
    plain = [i.name for i in items if not i.mechanical]
    print(f"magic items: {len(items) - len(plain)} of {len(items)} by numbers")
    if show:
        print("  " + ", ".join(plain))


if __name__ == "__main__":
    main()
