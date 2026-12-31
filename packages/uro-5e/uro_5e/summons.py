"""Creatures a spell calls up. Those with a stat block of their own use it; those whose block is
written inside the spell are made here from the spell's level (SRD 5.2.1)."""

from __future__ import annotations

from typing import Any

from uro_5e.bodies import Body, from_monster, spell_numbers
from uro_5e.compile import Act
from uro_5e.content import table

_IMMUNE = [{"k": "immune", "type": t} for t in ("poison", "psychic")] + [
    {"k": "condition_immune", "name": n}
    for n in ("charmed", "frightened", "paralyzed", "poisoned", "exhaustion")
]


def _body(
    a: Body,
    name: str,
    kind: str,
    size: str,
    ac: int,
    hp: int,
    speeds: dict[str, int],
    scores: tuple[int, ...],
    acts: list[Act],
    multi: int = 1,
    **more: Any,
) -> Body:
    abilities = dict(zip(("str", "dex", "con", "int", "wis", "cha"), scores, strict=True))
    saves = {k: (v - 10) // 2 for k, v in abilities.items()}
    return Body(
        id="",
        owner="",
        team="",
        name=name,
        kind=kind,
        size=size,
        ac=ac,
        hp=hp,
        max_hp=hp,
        speeds=speeds,
        abilities=abilities,
        saves=saves,
        pb=a.pb,
        level=a.level,
        own_acts=acts,
        summon={"multi": multi},
        **more,
    )


def _strike(
    name: str, bonus: int, dice: str, kind: str, *, reach: int = 5, range_: int = 0, extra: Any = ()
) -> Act:
    return Act(
        id=name.lower().replace(" ", "-"),
        name=name,
        target={"count": 1},
        attack={
            "kind": "ranged" if range_ else "melee",
            "bonus": bonus,
            "reach": reach,
            "range": range_,
            "long": range_,
        },
        hit=[{"op": "damage", "dice": dice, "type": kind}, *extra],
    )


def make(a: Body, act: Act, level: int, opts: dict[str, Any]) -> list[Body]:
    want = act.target["summon"]
    dc, bonus, m = spell_numbers(a, act.id)
    stat = want["stat"]
    if stat == "draconic-spirit":
        breath = Act(
            id="breath-weapon",
            name="Breath Weapon",
            save={"ability": "dex", "dc": dc},
            target={"area": {"shape": "cone", "size": 30}, "range": 0, "who": "enemy"},
            fail=[{"op": "damage", "dice": "2d6", "type": "fire"}],
            success=[{"op": "half"}],
        )
        got = [
            _body(
                a,
                "Draconic Spirit",
                "dragon",
                "large",
                14 + level,
                50 + 10 * (level - 5),
                {"walk": 30, "fly": 60, "swim": 30},
                (19, 14, 17, 10, 14, 14),
                [_strike("Rend", bonus, f"1d6+{4 + level}", "piercing", reach=10), breath],
                level // 2,
                passive=[
                    {"k": "resist", "type": t}
                    for t in ("acid", "cold", "fire", "lightning", "poison")
                ],
            )
        ]
        got[0].summon["also"] = "breath-weapon"
    elif stat == "giant-insect":
        got = [
            _body(
                a,
                "Giant Insect",
                "beast",
                "large",
                11 + level,
                30 + 10 * (level - 4),
                {"walk": 40, "climb": 40},
                (17, 13, 15, 4, 14, 3),
                [
                    _strike(
                        "Poison Jab",
                        bonus,
                        f"1d6+{3 + level}",
                        "piercing",
                        reach=10,
                        extra=[{"op": "damage", "dice": "1d4", "type": "poison"}],
                    )
                ],
                level // 2,
            )
        ]
    elif stat == "otherworldly-steed":
        speeds = {"walk": 60} | ({"fly": 60} if level >= 4 else {})
        got = [
            _body(
                a,
                "Otherworldly Steed",
                "celestial",
                "large",
                10 + level,
                5 + 10 * level,
                speeds,
                (18, 12, 14, 6, 12, 8),
                [_strike("Otherworldly Slam", bonus, f"1d8+{level}", "radiant")],
            )
        ]
    elif stat == "animated-object":
        dice = f"{1 + level - 5}d4+3"
        got = [
            _body(
                a,
                f"Animated Object {i + 1}",
                "construct",
                "medium",
                15,
                10,
                {"walk": 30},
                (16, 10, 10, 3, 3, 1),
                [_strike("Slam", bonus, dice, "force")],
                passive=list(_IMMUNE),
            )
            for i in range(max(1, m))
        ]
    else:
        if opts.get("form") in table("monsters") and act.id == "find-familiar":
            stat = opts["form"]
        n = want.get("count", 1) + act.scale.get("count", 0) * max(0, level - act.level)
        got = [from_monster(stat, "", "", "") for _ in range(n)]
    for b in got:
        b.summon |= {
            "lasting": bool(want.get("lasting")),
            "passive": bool(want.get("passive")),
            "dc": dc,
            "bonus": bonus,
            "mod": m,
        }
        b.summon["conc"] = act.concentration
    return got
