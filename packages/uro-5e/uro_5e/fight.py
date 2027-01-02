"""The fight: turns, attacks, saves, damage, conditions, movement, reactions, spells.

`Play` holds a copy of the fight's state and the dice, and changes the copy; the ruleset hands the
result back. Nothing here keeps anything between calls, so a fight replays from its choices.

Who asks for what: a player's turn comes in as one or more steps (`step`), a creature's turn is
planned by `uro_5e.planner`. Both end up in the same methods.
"""

from __future__ import annotations

import math
import re
from collections.abc import Sequence
from typing import Any, TypeVar

from pydantic import Field
from uro_core.rulesets.base import ActionRefused, EncounterState
from uro_core.rulesets.rng import Rng

from uro_5e import character as ch
from uro_5e import grid
from uro_5e.bodies import (
    REACTIONS,
    Body,
    Eff,
    Mod,
    attacks_of,
    from_character,
    from_monster,
    sorcerous,
    spell_numbers,
    unburdened,
    weapon_act,
)
from uro_5e.compile import Act, Op, spell
from uro_5e.content import cr_value, rows, table

T = TypeVar("T")
Cell = tuple[int, int]
ALLY = {"adv": "Advantage", "dis": "Disadvantage"}
OUT = ("incapacitated", "paralyzed", "petrified", "stunned", "unconscious", "banished")


_UNLIVING = ("construct", "undead", "elemental")
SMITES = ("divine-smite", "searing-smite", "shining-smite", "ensnaring-strike")


class Refused(ActionRefused):
    """A step the rules don't allow now, in words for the player."""


class Dice(Rng):
    """The dice handed in, counting how often they fall: a turn that has rolled can't be taken back
    for what the roll showed (`Fifth._steps`)."""

    def __init__(self, rng: Rng) -> None:
        self.rng, self.thrown = rng, 0

    def die(self, sides: int) -> int:
        self.thrown += 1
        return self.rng.die(sides)

    def d20(self) -> int:
        self.thrown += 1
        return self.rng.d20()

    def roll(self, n: int, sides: int) -> int:
        self.thrown += 1
        return self.rng.roll(n, sides)

    def choice(self, seq: Sequence[T]) -> T:
        self.thrown += 1
        return self.rng.choice(seq)


class Zone(EncounterState):
    encounter_id: str = ""
    id: int
    name: str
    spell: str = ""
    source: str
    team: str
    level: int = 0
    dc: int = 0
    cells: list[Cell] = Field(default_factory=list)
    at: Cell = (0, 0)
    spec: dict[str, Any] = Field(default_factory=dict)
    area: dict[str, Any] = Field(default_factory=dict)
    who: str = "any"
    act: Act | None = None
    rounds: int = 0
    conc: str = ""
    touched: list[str] = Field(default_factory=list)
    dealt: int = 0
    turns: int = 0
    choice: str = ""


class Fight(EncounterState):
    bodies: dict[str, Body] = Field(default_factory=dict)
    order: list[str] = Field(default_factory=list)
    turn: int = 0
    round: int = 1
    ground: str = ""
    walls: list[Cell] = Field(default_factory=list)
    rough: list[Cell] = Field(default_factory=list)
    zones: list[Zone] = Field(default_factory=list)
    count: int = 0
    started: bool = False
    taken: int = 0  # turns of every body so far
    steered: bool = False  # whether a player has chosen anything in it
    last: list[str] = Field(default_factory=list)
    stood: list[str] = Field(default_factory=list)  # who came into it on their feet


TRANSMUTED = ("acid", "cold", "fire", "lightning", "poison", "thunder")
PER_TURN = ("sneak", "colossus", "stun", "savage", "cleave", "lifedrinker", "divine_strike",
            "soaked", "frenzy", "brutal")  # fmt: skip
_DICE = re.compile(r"([+-]?)(\d+)(?:d(\d+))?")


def leaning(adv: bool, dis: bool) -> str:
    return "" if adv == dis else "Advantage" if adv else "Disadvantage"


class Play:
    def __init__(self, st: Fight, rng: Rng, *, copy: bool = True) -> None:
        """`copy=False` only to look: what is asked of it must leave the fight as it was."""
        self.st = st.model_copy(deep=True) if copy else st
        self.rng: Rng = Dice(rng)
        self.log: list[str] = []
        self.rolls: dict[str, list[dict[str, Any]]] = {}
        self.depth = 0
        self.shared: dict[str, int] | None = None  # an area's damage is rolled once for everyone
        self.burst: list[Cell] | None = None  # where the area being resolved comes from
        self.gentle = ""  # whom this blow means to knock out, not to kill
        self.ranged = False  # whether the attack being resolved comes from afar
        self.natural = 0  # the die of the last attack roll
        self.helped = ""  # what changed the last d20 test, for the player's view of it
        self.took: dict[str, int] = {}  # the last damage dealt, by type
        self.total = 0  # the last check's total
        self.faces: list[int] = []  # what the last dice showed
        self.short = 0  # by how much the last save failed
        self.lean_ = 0  # the attack being resolved: 1 with Advantage, -1 with Disadvantage
        self.empower = 0  # damage dice a sorcerer may still reroll for the spell being cast
        self.seeking = False
        self.transmute = ""
        self.choice = ""  # what the caster chose of a spell that leaves a choice

    # --- small things ----------------------------------------------------------------------

    def b(self, body_id: str) -> Body:
        return self.st.bodies[body_id]

    def say(self, text: str) -> None:
        self.log.append(text)

    def next_id(self) -> int:
        self.st.count += 1
        return self.st.count

    def alive(self) -> list[Body]:
        return [b for b in self.st.bodies.values() if b.up]

    def foes(self, me: Body) -> list[Body]:
        team = self.team(me)
        return [
            b
            for b in self.alive()
            if self.team(b) != team and not self.away(b) and not self.parted(me, b)
        ]

    def allies(self, me: Body) -> list[Body]:
        team = self.team(me)
        return [
            b
            for b in self.st.bodies.values()
            if self.team(b) == team and not (b.dead or b.fled or b.gone)
        ]

    def team(self, b: Body) -> str:
        for e in b.effects:
            if e.dominated and e.source in self.st.bodies:
                return self.st.bodies[e.source].team
        return b.team

    def away(self, b: Body) -> bool:
        return self.is_(b, "banished") or any(m["k"] == "ethereal" for m in self.mods(b))

    def size(self, b: Body) -> int:
        grown = sum(m["v"] for m in self.mods(b) if m["k"] == "size")
        order = list(grid.SIZE)
        at = min(len(order) - 1, max(0, order.index(b.size) + grown))
        return grid.SIZE[order[at]]

    def gap(self, a: Body, b: Body) -> int:
        return grid.gap(a.pos, grid.SIZE[a.size], b.pos, grid.SIZE[b.size])

    # --- modifiers -------------------------------------------------------------------------

    def mods(self, b: Body) -> list[Mod]:
        out = list(b.passive)
        for e in b.effects:
            out += e.mods
        best: dict[str, list[Mod]] = {}  # two paladins' auras don't add up
        for z in self.st.zones:
            if z.spec.get("mods") and z.team == b.team and self.in_zone(b, z):
                out += z.spec["mods"]
            if z.spec.get("mods_all") and self.in_zone(b, z):
                out += z.spec["mods_all"]
        for ally in self.st.bodies.values():
            if ally.team != b.team:
                continue
            # few have an aura, and this is asked for every roll: look for one before anything else
            auras = [m for m in ally.passive if m["k"] == "ally_aura"]
            if auras and ally.up and not self.any(ally, OUT):
                for m in auras:
                    if ally.id == b.id or self.gap(ally, b) <= m["feet"]:
                        key, worth = m.get("only", ally.id), m["mods"][0].get("v", 0)
                        if key not in best or best[key][0].get("v", 0) < worth:
                            best[key] = m["mods"]
        for gifts in best.values():
            out += gifts
        return out

    def is_(self, b: Body, condition: str) -> bool:
        if condition in ("incapacitated",):
            return self.any(b, OUT)
        return any(condition in e.conditions for e in b.effects) or (
            condition == "unconscious" and b.hp <= 0
        )

    def any(self, b: Body, names: tuple[str, ...]) -> bool:
        return b.hp <= 0 or any(c in names for e in b.effects for c in e.conditions)

    def can_act(self, b: Body) -> bool:
        return b.up and not self.any(b, OUT)

    def immune_to(self, b: Body, condition: str) -> bool:
        for m in self.mods(b):
            if m["k"] == "condition_immune" and m["name"] == condition:
                return True
        if condition == "poisoned" and self.is_(b, "petrified"):
            return True
        if b.sheet.get("classes") and condition in ("charmed", "frightened"):
            return "mindless-rage" in b.traits and self.raging(b)
        return False

    def dodging(self, b: Body) -> bool:
        return bool(b.flags.get("dodge")) and not self.any(b, OUT) and self.speed(b) > 0

    def feared(self, b: Body) -> list[Body]:
        """Whom it is frightened of."""
        who = {e.source for e in b.effects if "frightened" in e.conditions}
        return [x for x in self.st.bodies.values() if x.id in who and x.here and x.id != b.id]

    def afraid(self, b: Body) -> bool:
        """Frightened, with what it fears in sight."""
        return self.is_(b, "frightened") and any(self.cover(b, x) < 99 for x in self.feared(b))

    def exposed(self, b: Body) -> bool:
        """Whether some foe could simply see it, were it not hiding."""
        was = b.flags.pop("hidden", None)
        enough = 2 if b.sheet.get("species") == "halfling" else 5  # Naturally Stealthy
        seen = any(
            self.can_act(f) and self.sees(f, b) and self.cover(f, b) < enough for f in self.foes(b)
        )
        if was is not None:
            b.flags["hidden"] = was
        return seen

    def raging(self, b: Body) -> bool:
        return any(e.name == "Rage" for e in b.effects)

    def eff(self, b: Body, name: str) -> Eff | None:
        return next((e for e in b.effects if e.name == name), None)

    # --- dice ------------------------------------------------------------------------------

    def roll(self, expr: str, *, crit: bool = False, top: bool = False, low: int = 0) -> int:
        total = 0
        self.faces = []
        for sign, n, sides in _DICE.findall(expr.replace(" ", "")):
            if sides:
                count = int(n) * (2 if crit else 1)
                thrown = [
                    int(sides) if top else max(low, self.rng.die(int(sides))) for _ in range(count)
                ]
                self.faces += thrown
                got = sum(thrown)
            else:
                got = int(n)
            total += -got if sign == "-" else got
        return total

    def d20(self, b: Body, adv: bool, dis: bool) -> tuple[int, list[int]]:
        dice = [self.rng.d20()]
        if adv != dis:
            dice.append(self.rng.d20())
        if any(m["k"] == "lucky" for m in self.mods(b)):
            dice = [self.rng.d20() if d == 1 else d for d in dice]
        return (max(dice) if adv and not dis else min(dice) if dis and not adv else dice[0]), dice

    def show(
        self,
        b: Body,
        what: str,
        dice: list[int],
        bonus: int,
        against: int,
        band: str,
        total: int | None = None,
        *,
        kept: int | None = None,
        way: str = "",
    ) -> None:
        """A roll as its player sees it. What else went into the total (a die added, a floor under
        it) is named, so the numbers always give the result."""
        kept = (dice[0] if dice else 0) if kept is None else kept
        if kept not in dice:  # rolled again, or a feature's 20: the first dice no longer say it
            dice = [kept]
        plain = kept + bonus
        total = plain if total is None else total
        parts = []
        if self.helped or total != plain:
            parts = [{"from": "rule", "name": self.helped or "a feature", "step": total - plain}]
        self.rolls.setdefault(b.owner, []).append(
            {
                "stat": what,
                "dice": dice,
                "modifier": bonus,
                "total": total,
                "against": against,
                "band": band,
                **({"kept": kept, "with": way} if way and len(dice) > 1 else {}),
                **({"parts": parts} if parts else {}),
            }
        )

    def lean(self, b: Body, on: str, *more: str) -> tuple[bool, bool]:
        """Advantage and disadvantage from a body's own modifiers, for a kind of roll."""
        keys = {on, *more}
        adv = dis = False
        for e in [None, *b.effects]:
            for m in b.passive if e is None else e.mods:
                if m["k"] not in ("adv", "dis") or m.get("on") not in keys:
                    continue
                if m.get("if") == "bloodied" and b.hp * 2 > b.max_hp:
                    continue
                adv, dis = adv or m["k"] == "adv", dis or m["k"] == "dis"
                if m.get("once") and e is not None:
                    e.mods = [x for x in e.mods if x is not m]
        for z in self.st.zones:
            if z.spec.get("mods") and z.team == b.team and self.in_zone(b, z):
                adv = adv or any(m["k"] == "adv" and m.get("on") in keys for m in z.spec["mods"])
        return adv, dis

    def plus(self, b: Body, kind: str, *on: str) -> int:
        """Flat and rolled bonuses of one kind ("attack", "save", "check", "damage")."""
        total = 0
        for m in self.mods(b):
            if (
                m["k"] == kind
                and (not m.get("on") or m["on"] in on)
                and (not m.get("when") or m["when"] in on)
            ):
                total += int(m.get("v", 0)) + (self.roll(m["dice"]) if m.get("dice") else 0)
        return total

    # --- saves and checks ------------------------------------------------------------------

    def save(
        self,
        b: Body,
        ability: str,
        dc: int,
        *vs: str,
        adv: bool = False,
        dis: bool = False,
        source: str = "",
    ) -> bool:
        if ability in ("str", "dex") and self.any(
            b, ("paralyzed", "petrified", "stunned", "unconscious")
        ):
            self.say(f"{b.id} can't resist ({ability.upper()} save failed)")
            self.short = dc
            if b.use_of("legendary-resistance"):  # a save failed unrolled is failed all the same
                b.spend("legendary-resistance")
                self.say(f"{b.id} shrugs it off (Legendary Resistance)")
                self.short = 0
                return True
            return False
        self.helped = ""
        a, d = self.lean(b, "save", f"save:{ability}", *(f"save_vs:{v}" for v in vs))
        if ability == "dex":
            d = d or self.is_(b, "restrained")
            a = a or self.dodging(b)
        if ability == "str" and self.raging(b):
            a = True
        adv, dis = a or adv, d or dis
        bonus = (
            b.saves.get(ability, b.mod(ability)) - 2 * b.exhaustion + self.plus(b, "save", ability)
        )
        roll, dice = self.d20(b, adv, dis)
        total = roll + bonus
        ok = total >= dc
        if not ok and ability == "str" and any(m["k"] == "might" for m in self.mods(b)):
            total, self.helped = max(total, b.abilities["str"]), "Indomitable Might"
            ok = total >= dc
        if not ok and b.sheet.get("classes"):
            ok, total, roll = self._second_chance(b, bonus, dc, total, roll)
        if not ok and b.use_of("legendary-resistance"):
            b.spend("legendary-resistance")
            self.say(f"{b.id} shrugs it off (Legendary Resistance)")
            ok, self.helped = True, "Legendary Resistance"
        self.short = 0 if ok else dc - total
        self.say(f"{b.id} {ability.upper()} save {total} vs {dc}: {'success' if ok else 'failure'}")
        band = "success" if ok else "failure"
        way = leaning(adv, dis)
        self.show(b, f"{ability} save", dice, bonus, dc, band, total, kept=roll, way=way)
        return ok

    def _second_chance(
        self, b: Body, bonus: int, need: int, total: int, roll: int
    ) -> tuple[bool, int, int]:
        """What a character can spend to turn a failed save: their own, best first. Gives back
        whether it did, the total, and the die that counts."""
        ways: list[tuple[str, int]] = []
        if self.wants(b, "indomitable") and b.use_of("indomitable"):
            ways.append(("indomitable", bonus + ch.levels(b.sheet)["fighter"]))
        if ch.levels(b.sheet).get("monk", 0) >= 14 and b.use_of("focus"):
            ways.append(("focus", bonus))
        for key, extra in ways:
            b.spend(key)
            roll = self.rng.d20()
            total, self.helped = roll + extra, key.replace("-", " ").title()
            self.say(f"{b.id} rerolls ({key.replace('-', ' ')})")
            if total >= need:
                return True, total, roll
        ok, total = self._lucky_die(b, need, total)
        if ok:
            return True, total, roll
        if b.sheet.get("inspiration") and self.wants(b, "inspiration"):
            b.sheet["inspiration"] = False
            roll = self.rng.d20()
            total, self.helped = roll + bonus, "Heroic Inspiration"
            self.say(f"{b.id} rerolls (Heroic Inspiration)")
            if total >= need:
                return True, total, roll
        if b.use_of("stroke-of-luck"):
            b.spend("stroke-of-luck")
            roll, total, self.helped = 20, 20 + bonus, "Stroke of Luck"
        return total >= need, total, roll

    def _lucky_die(self, b: Body, need: int, total: int) -> tuple[bool, int]:
        """A die added to a failed d20 test: a bard's gift, a fiend's luck."""
        die = b.flags.get("inspired")
        if die and need - total <= int(die[1:]):
            b.flags.pop("inspired")
            total += self.rng.die(int(die[1:]))
            self.say(f"{b.id} adds Bardic Inspiration")
            self.helped = "Bardic Inspiration"
        if total < need and b.use_of("dark-ones-own-luck") and need - total <= 10:
            b.spend("dark-ones-own-luck")
            total += self.rng.die(10)
            self.say(f"{b.id} adds the Dark One's Own Luck")
            self.helped = "Dark One's Own Luck"
        return total >= need, total

    def check(self, b: Body, skill: str, dc: int, *vs: str) -> bool:
        ability = ch.SKILLS.get(skill, skill)
        a, d = self.lean(b, "check", f"check:{ability}", f"check:{skill}", *vs)
        d = d or self.is_(b, "poisoned") or self.afraid(b)
        base = b.skills.get(skill, b.mod(ability))
        if (
            self.raging(b)
            and ch.levels(b.sheet).get("barbarian", 0) >= 3
            and skill in ("acrobatics", "intimidation", "perception", "stealth", "survival")
            and b.mod("str") >= b.mod(ability)
        ):  # Primal Knowledge: raging, these are feats of strength
            base += b.mod("str") - b.mod(ability)
            ability = "str"
        if ability == "str" and self.raging(b):
            a = True
        self.helped = ""
        bonus = base - 2 * b.exhaustion + self.plus(b, "check", ability, skill)
        roll, dice = self.d20(b, a, d)
        way = leaning(a, d)
        floor = max([0, *(m["v"] for m in self.mods(b)
                          if m["k"] == "check_floor" and m["on"] == ability)])  # fmt: skip
        if "reliable-talent" in b.traits and skill in b.sheet.get("skills", []) and floor < 10:
            floor = 10
            self.helped = "Reliable Talent" if roll < 10 else ""
        self.total = max(roll, floor) + bonus
        if ability == "str" and any(m["k"] == "might" for m in self.mods(b)):
            if self.total < b.abilities["str"]:
                self.total, self.helped = b.abilities["str"], "Indomitable Might"
        ok = self.total >= dc
        if not ok and b.sheet.get("classes"):
            ok, self.total = self._lucky_die(b, dc, self.total)
            if (
                not ok
                and ch.levels(b.sheet).get("fighter", 0) >= 2
                and b.use_of("second-wind")
                and dc - self.total <= 10
            ):  # Tactical Mind: spent only when it turns the check
                more = self.rng.die(10)
                if self.total + more >= dc:
                    b.spend("second-wind")
                    self.say(f"{b.id} adds Tactical Mind")
                    ok, self.total, self.helped = True, self.total + more, "Tactical Mind"
            if not ok and b.use_of("stroke-of-luck"):
                b.spend("stroke-of-luck")
                roll, self.total, self.helped = 20, 20 + bonus, "Stroke of Luck"
                ok = self.total >= dc
        self.say(f"{b.id} {skill} {self.total} vs {dc}: {'success' if ok else 'failure'}")
        band = "success" if ok else "failure"
        self.show(b, skill, dice, bonus, dc, band, self.total, kept=roll, way=way)
        return ok

    # --- being hit -------------------------------------------------------------------------

    def ac(self, b: Body, ranged: bool = False) -> int:
        bare = not b.sheet.get("armor") and not b.sheet.get("shield")
        mods = [
            m
            for m in self.mods(b)
            if (not m.get("ranged") or ranged) and (not m.get("unarmored") or bare)
        ]
        ac = b.ac
        for m in mods:
            if m["k"] == "ac_base" and not b.sheet.get("armor"):
                shield = 2 if b.sheet.get("shield") else 0
                ac = max(ac, m["v"] + b.mod("dex") + shield)
        ac += sum(m["v"] for m in mods if m["k"] == "ac")
        for m in mods:
            if m["k"] == "ac_min":
                ac = max(ac, m["v"])
        return ac

    def cover(self, a: Body, b: Body) -> int:
        """AC and Dexterity saves from what stands between: 2 for someone, 5 for a corner, 99 for
        a wall across every line, or for the belly of whatever swallowed one of them."""
        if self.parted(a, b):
            return 99
        return self.cover_from(grid.cells_of(a.pos, grid.SIZE[a.size]), b, a.id)

    def parted(self, a: Body, b: Body) -> bool:
        """Whether one of them is inside a creature and the other isn't."""
        at, bt = a.flags.get("swallowed_by"), b.flags.get("swallowed_by")
        return at != bt and at != b.id and bt != a.id

    def walls(self) -> set[Cell]:
        out = {(c[0], c[1]) for c in self.st.walls}
        for z in self.st.zones:
            if z.spec.get("solid"):
                out |= {(c[0], c[1]) for c in z.cells}
        return out

    def cover_from(self, src: list[Cell], b: Body, skip: str = "") -> int:
        walls = self.walls()
        lines = [grid.line(x, y) for x in src for y in grid.cells_of(b.pos, grid.SIZE[b.size])]
        blocked = [any(c in walls for c in cells) for cells in lines]
        if all(blocked):
            return 99
        if sum(blocked) * 2 >= len(blocked):
            return 5
        for z in self.st.zones:
            if z.spec.get("cover"):
                screen = {tuple(c) for c in z.cells}
                if all(any(c in screen for c in cells) for cells in lines):
                    return int(z.spec["cover"])
        between = {
            c
            for o in self.alive()
            if o.id not in (skip, b.id)
            for c in grid.cells_of(o.pos, grid.SIZE[o.size])
        }
        clear = min(sum(c in between for c in cells) for cells in lines)
        return 2 if clear or any(blocked) else 0

    def in_zone(self, b: Body, z: Zone) -> bool:
        if z.spec.get("follow"):
            src = self.st.bodies.get(z.source)
            return bool(src) and (b.id == z.source or self.gap(src, b) <= z.area.get("size", 0))  # type: ignore[arg-type]
        cells = {tuple(c) for c in z.cells}
        return any(c in cells for c in grid.cells_of(b.pos, grid.SIZE[b.size]))

    def sees(self, a: Body, b: Body) -> bool:
        mods = self.mods(a)
        if any(m["k"] == "blindsight" and self.gap(a, b) <= m["v"] for m in mods):
            return True
        if self.is_(a, "blinded"):
            return False
        for z in self.st.zones:
            if z.spec.get("obscured") and (self.in_zone(b, z) or self.in_zone(a, z)):
                return False
            if z.spec.get("opaque") and {tuple(c) for c in z.cells} & set(grid.line(a.pos, b.pos)):
                return False
        if self.is_(b, "invisible") or b.flags.get("hidden"):
            if any(m["k"] == "no_invisible" for m in self.mods(b)):
                return True
            return any(m["k"] == "see_invisible" for m in mods) and not b.flags.get("hidden")
        return True

    def edge(self, a: Body, t: Body, act: Act, ranged: bool, dist: int) -> tuple[bool, bool]:
        """Advantage and Disadvantage on an attack."""
        atk = act.attack or {}
        # a creature's own blows are blows of strength, when nothing says otherwise
        ability = atk.get("ability") or ("str" if atk.get("kind") == "melee" and a.monster else "")
        adv, dis = self.lean(
            a,
            "attack",
            *([f"attack:{ability}"] if ability else []),
            *(["attack:spell"] if act.level or act.school else []),
        )
        adv = adv or bool(atk.get("advantage"))
        if ch.levels(a.sheet).get("ranger", 0) >= 17:  # Precise Hunter
            adv = adv or any(e.spell == "hunters-mark" and e.source == a.id for e in t.effects)
        dis = dis or bool(atk.get("hampered"))
        if when := atk.get("advantage_if"):
            adv = (
                adv
                or {
                    "grappled": t in self.held_by(a),
                    "first_round": self.st.round == 1,
                    "hurt": t.hp < t.max_hp,
                }[when]
            )
        dis = dis or any(self.is_(a, c) for c in ("blinded", "poisoned", "prone", "restrained"))
        if self.afraid(a):
            dis = True
        if any("grappled" in e.conditions and e.source != t.id for e in a.effects):
            dis = True
        if not self.sees(t, a):
            adv = True
        if not self.sees(a, t):
            dis = True
        if any(
            self.is_(t, c)
            for c in ("blinded", "paralyzed", "petrified", "restrained", "stunned", "unconscious")
        ):
            adv = True
        if self.is_(t, "prone"):
            adv, dis = adv or dist <= 5, dis or dist > 5
        if self.dodging(t) and self.sees(t, a):
            dis = True
        if t.flags.get("reckless"):
            adv = True
        if a.flags.get("reckless") and ability == "str":
            adv = True
        for e in t.effects:
            for m in e.mods:
                if (
                    m["k"] == "adv_vs"
                    and (not m.get("by") or m["by"] == a.id)
                    and m.get("not_by") != a.id
                ):
                    adv = True
                    if m.get("once"):
                        e.mods = [x for x in e.mods if x is not m]
        for m in self.mods(t):
            if m["k"] == "dis_vs" and (not m.get("kinds") or a.kind in m["kinds"]):
                if not any(
                    x["k"] in ("blindsight", "see_invisible") for x in self.mods(a)
                ) or m.get("kinds"):
                    dis = True
        for m in self.mods(a):
            if m["k"] == "pack" and any(
                x.id != a.id and x.up and self.gap(x, t) <= 5 and not self.any(x, OUT)
                for x in self.allies(a)
            ):
                adv = True
            if m["k"] == "adv_vs_grappled" and any(
                "grappled" in e.conditions and e.source == a.id for e in t.effects
            ):
                adv = True
            if m["k"] == "dis_against_source" and m.get("source") == t.id:
                dis = True
            if m["k"] == "adv_vs_kind" and t.kind == m["kind"]:
                adv = True
        if ranged:
            dis = dis or dist > (atk.get("range") or 9999)
            dis = dis or any(
                self.gap(f, a) <= 5 and not self.any(f, OUT) and self.sees(f, a)
                for f in self.foes(a)
            )
        props = atk.get("props", "")
        if "Heavy" in props and a.abilities.get("dex" if ranged else "str", 10) < 13:
            dis = True
        if adv and any(m["k"] == "elusive" for m in self.mods(t)) and not self.any(t, OUT):
            adv = False
        return adv, dis

    # --- the attack ------------------------------------------------------------------------

    def attack(self, a: Body, t: Body, act: Act, *, opts: dict[str, Any] | None = None) -> bool:
        """One attack roll and what follows. True on a hit."""
        opts = opts or {}
        atk = act.attack or {}
        far = atk.get("kind") == "both" and self.gap(a, t) > atk.get("reach", 5)
        if (far and atk.get("thrown")) or any(o.get("thrown") for o in act.hit):
            act = act.model_copy(deep=True)
            if far and atk.get("thrown"):
                act.hit[0]["dice"] = atk["thrown"]
            act.hit = [o for o in act.hit if far or not o.get("thrown")]
        dist = self.gap(a, t)
        melee_reach = atk.get("reach", 5) if atk["kind"] in ("melee", "both") else 0
        ranged = atk["kind"] == "ranged" or (atk["kind"] == "both" and dist > melee_reach)
        adv, dis = self.edge(a, t, act, ranged, dist)
        for m in list(self.mods(t)):
            if m["k"] == "sanctuary" and not self.save(a, "wis", m.get("dc", 13), "magic"):
                self.say(f"{a.id} can't bring itself to strike {t.id}")
                return False
        brutal = (
            bool(opts.get("brutal"))
            and a.flags.get("reckless")
            and ch.levels(a.sheet).get("barbarian", 0) >= 9
            and not a.flags.get("brutal")
            and atk.get("ability") == "str"
            and adv
            and not dis
        )
        if brutal:
            adv = False  # its Advantage is the price of a Brutal Strike
        opts = {**opts, "brutal": opts["brutal"] if brutal else None}
        cover = 0 if act.target.get("no_cover") else self.cover(a, t)
        if cover == 99:
            self.say(f"{t.id} is behind total cover")
            return False
        bonus = int(atk.get("bonus", 0)) - 2 * a.exhaustion
        bonus += self.plus(a, "attack", "spell" if act.level or act.school else "weapon")
        for e in t.effects:  # a Sundering Blow opens the way for somebody else
            for m in list(e.mods):
                if m["k"] == "attack_vs" and m.get("not_by") != a.id:
                    bonus += m["v"]
                    e.mods = [x for x in e.mods if x is not m]
        self.helped, self.ranged = "", ranged
        roll, dice = self.d20(a, adv, dis)
        way = leaning(adv, dis)
        ac = self.ac(t, ranged) + cover
        need = 20
        for m in self.mods(a):
            if m["k"] == "crit" and (m.get("when") != "weapon" or not act.school):
                need = min(need, m["v"])
        close = dist <= 5 and self.any(t, ("paralyzed", "unconscious"))
        total = roll + bonus
        hit = roll != 1 and (roll >= need or total >= ac)
        if not hit and a.sheet.get("classes"):
            hit, total, roll = self._turn_miss(a, bonus, ac, total, roll, act)
        crit = roll >= need
        self.natural = roll
        images = next(
            (m for e in t.effects for m in e.mods if m["k"] == "images" and m["v"] > 0), None
        )
        if (
            hit
            and images
            and not any(m["k"] in ("blindsight", "see_invisible") for m in self.mods(a))
        ) and any(self.rng.die(6) >= 3 for _ in range(images["v"])):
            images["v"] -= 1
            self.say(f"{a.id} strikes an image of {t.id}")
            self.show(a, act.name, dice, bonus, ac, "miss", total, kept=roll, way=way)
            self._reveal(a)
            if act.target.get("burst"):
                self._burst(a, t, act)
            return False
        if hit and not crit:
            hit = not self._guarded(t, a, act, total, ac, ranged)
        crit = hit and (crit or close)
        if crit and any(m["k"] == "no_crit" for m in self.mods(t)):
            crit = False
        lean = f" with {way}" if way else ""
        band = "critical hit" if crit else "hit" if hit else "miss"
        self.say(f"{a.id} {act.name} at {t.id}: {total}{lean} vs AC {ac}: {band}")
        self.show(a, act.name, dice, bonus, ac, band, total, kept=roll, way=way)
        self._reveal(a)
        if hit:
            t.flags["hit_by"] = a.id
            gentle, self.gentle = self.gentle, t.id if opts.get("nonlethal") and not ranged else ""
            self.lean_ = (adv and not dis) - (dis and not adv)
            self._land(a, t, act, crit, adv and not dis, ranged, opts)
            self.gentle = gentle
        else:
            self._missed(a, t, act)
        if act.target.get("burst"):
            self._burst(a, t, act)
        return hit

    def _turn_miss(
        self, a: Body, bonus: int, ac: int, total: int, roll: int, act: Act
    ) -> tuple[bool, int, int]:
        """What turns a miss into a hit. Gives back whether it does, the total and the die."""
        if act.school and self.seeking and a.use_of("sorcery-points"):  # Seeking Spell
            self.seeking = False
            roll = self.rng.d20()
            total, self.helped = roll + bonus, "Seeking Spell"
            self.say(f"{a.id} rerolls (Seeking Spell)")
            if roll == 20 or (roll != 1 and total >= ac):
                return True, total, roll
        if any(m["k"] == "peerless" for m in a.passive) and not a.flags.get("peerless"):
            a.flags["peerless"] = True
            self.say(f"{a.id} finds the opening anyway (Peerless Aim)")
            self.helped = "Peerless Aim"
            return True, max(total, ac), roll
        if a.use_of("stroke-of-luck"):
            a.spend("stroke-of-luck")
            self.helped = "Stroke of Luck"  # the roll is a 20
            return True, 20 + bonus, 20
        if a.sheet.get("inspiration") and self.wants(a, "inspiration") and ac - total <= 8:
            a.sheet["inspiration"] = False
            roll = self.rng.d20()
            total, self.helped = roll + bonus, "Heroic Inspiration"
            self.say(f"{a.id} rerolls (Heroic Inspiration)")
            return roll == 20 or (roll != 1 and total >= ac), total, roll
        die = a.flags.get("inspired")
        if die and roll != 1 and ac - total <= int(die[1:]):
            a.flags.pop("inspired")
            total += self.rng.die(int(die[1:]))
            self.say(f"{a.id} adds Bardic Inspiration")
            self.helped = "Bardic Inspiration"
        return total >= ac and roll != 1, total, roll

    def wants(self, b: Body, key: str) -> Any:
        return b.sheet.get("reactions", {}).get(key, REACTIONS.get(key, True))

    def can_react(self, b: Body, key: str = "") -> bool:
        return (
            b.up
            and b.reaction
            and not self.any(b, OUT)
            and not any(m["k"] == "no_reactions" for m in self.mods(b))
            and (not key or bool(self.wants(b, key)))
        )

    def _guarded(self, t: Body, a: Body, act: Act, total: int, ac: int, ranged: bool) -> bool:
        """A reaction that turns this hit into a miss."""
        short = total - ac
        if short < 5 and self._shield(t):
            return True
        if t.monster and self.can_react(t, "parry") and not ranged:
            for r in t.stat.reactions:
                ward = next((o for o in r.ops() if o["op"] == "parry"), None)
                if ward and short < ward["ac"]:
                    t.reaction = False
                    self.say(f"{t.id} parries")
                    return True
        for ally in self.allies(t):
            if (
                ally.use_of("bardic-inspiration")
                and "cutting-words" in ally.traits
                and self.can_react(ally, "cutting-words")
            ):
                die = int(ch.class_row("bard", ch.levels(ally.sheet)["bard"])["die"][1:])
                if short < die // 2 and self.gap(ally, a) <= 60:
                    ally.spend("bardic-inspiration")
                    ally.reaction = False
                    cut = self.rng.die(die)
                    self.say(f"{ally.id} cuts in with words (-{cut})")
                    if cut > short:
                        return True
        return False

    def _shield(self, t: Body) -> bool:
        """The Shield spell, when it can be cast and is wanted."""
        if not self.can_react(t, "shield"):
            return False
        if self._protective(t, "Shield"):
            self._protect(t)
        elif level := self.slot_for(t, "shield", 1):
            self.pay(t, "shield", level)
        else:
            return False
        t.reaction = False
        self.lend(t, t, "Shield", [{"k": "ac", "v": 5}], {"kind": "start", "whose": "source"})
        self.say(f"{t.id} casts Shield")
        return True

    def _protective(self, b: Body, name: str) -> Act | None:
        """A mage's Protective Magic: Counterspell or Shield as a reaction, so many times a day."""
        if not b.monster or b.sheet.get("classes"):
            return None
        for r in b.stat.reactions:
            if re.search(rf"casts [^.]*\b{name}\b", r.text) and (not r.uses or b.use_of(r.id)):
                return r
        return None

    def _protect(self, b: Body) -> None:
        act = self._protective(b, "(?:Counterspell|Shield)")
        if act and act.uses:
            b.spend(act.id)

    def _missed(self, a: Body, t: Body, act: Act) -> None:
        atk = act.attack or {}
        if atk.get("mastery") == "graze" and a.mod(atk["ability"]) > 0:
            self.hurt(t, [(a.mod(atk["ability"]), act.hit[0]["type"])], a, note="graze")
        if act.miss:
            self.apply(act.miss, a, t, act, level=a.flags.get("casting_level", 0))
        elif act.level == 0 and act.school and any(m["k"] == "potent" for m in a.passive):
            self.apply([{**o, "half": True} for o in act.hit if o["op"] == "damage"], a, t, act)
        if "studied-attacks" in a.traits:
            self.lend(
                a,
                t,
                "Studied",
                [{"k": "adv_vs", "once": True, "by": a.id}],
                {"kind": "end", "whose": "source"},
            )

    def _burst(self, a: Body, t: Body, act: Act) -> None:
        burst = act.target["burst"]
        dc = spell_numbers(a, act.id)[0]
        shared, self.shared = self.shared, {}
        for b in list(self.st.bodies.values()):
            if b.here and not self.away(b) and self.gap(t, b) <= burst["size"]:
                if self.parted(t, b) or b.out:
                    continue
                if not self.save(b, burst["save"], dc, "magic"):
                    self.apply(burst["fail"], a, b, act, level=a.flags.get("casting_level", 0))
        self.shared = shared

    def _reveal(self, a: Body) -> None:
        a.flags.pop("hidden", None)
        for e in [e for e in a.effects if e.on_act]:
            self.drop(a, e, "ended")

    def _land(
        self, a: Body, t: Body, act: Act, crit: bool, adv: bool, ranged: bool, opts: dict[str, Any]
    ) -> None:
        """A hit's damage with everything that rides on it, then its other effects."""
        atk = act.attack or {}
        weapon = bool(atk.get("weapon"))
        ops = [dict(o) for o in act.hit]
        riders: list[tuple[int, str]] = []
        main = next((o["type"] for o in ops if o["op"] == "damage"), "bludgeoning")

        def ride(expr: str, kind: str, name: str = "") -> None:
            n = self.roll(expr, crit=crit)
            riders.append((n, kind if kind != "same" else main))
            if name:
                self.say(f"{name} +{n}")

        for e in t.effects:
            for m in e.mods:
                if m["k"] == "marked" and e.source == a.id:
                    d10 = m["type"] == "force" and "foe-slayer" in a.traits
                    ride("1d10" if d10 else m["dice"], m["type"], e.name)
                if m["k"] == "extra_from_source" and e.source == a.id:
                    ride(m["dice"], m["type"], e.name)
        for m in self.mods(a):
            if m["k"] == "extra" and (weapon or m.get("when") != "weapon"):
                ride(m["dice"], m["type"])
        for z in self.st.zones:
            if z.spec.get("extra") and z.source == a.id and self.in_zone(t, z):
                ride(
                    self.scaled(z.spec["extra"]["dice"], z.act, z.level)
                    if z.act
                    else z.spec["extra"]["dice"],
                    z.choice if z.choice in z.spec["extra"]["choice"] else z.spec["extra"]["type"],
                    z.name,
                )
        if a.sheet.get("classes"):
            self._class_riders(a, t, act, crit, adv, ranged, opts, ride)
        dealt = self._damage_ops(ops, a, t, act, crit, adv, riders)
        if pick := a.flags.pop("cunning", ""):
            self._cunning_effect(a, t, pick)
        rest = [o for o in ops if o["op"] != "damage" or o.get("later")]
        if act.save and act.save.get("on_hit") and t.up and not self.exempt(t, act):
            ok = self.save(
                t, act.save["ability"], act.save["dc"] or 8 + a.pb, "magic" if act.school else ""
            )
            self.apply(act.success if ok else act.fail, a, t, act, dealt=dealt)
        self.apply(rest, a, t, act, dealt=dealt)
        self.apply(act.always, a, t, act, dealt=dealt)
        if weapon:
            self._after_weapon(a, t, act, opts)
        if not ranged and self.gap(a, t) <= 5:
            for m in self.mods(t):
                if m["k"] == "thorns":
                    self.hurt(a, [(self.roll(m["dice"]), m["type"])], t, note="for coming close")
        self._answer(t, a)

    def charmed_by(self, b: Body, by: Body) -> bool:
        """Whether `b` can do `by` no harm."""
        return any("charmed" in e.conditions and e.source == by.id for e in b.effects)

    def _class_riders(
        self,
        a: Body,
        t: Body,
        act: Act,
        crit: bool,
        adv: bool,
        ranged: bool,
        opts: dict[str, Any],
        ride: Any,
    ) -> None:
        atk = act.attack or {}
        own, has, sheet = ch.levels(a.sheet), set(a.traits), a.sheet
        weapon, unarmed = bool(atk.get("weapon")), atk.get("weapon") == "unarmed"
        if self.raging(a) and atk.get("ability") == "str" and weapon:
            bonus = ch.class_row("barbarian", own["barbarian"])["rage_damage"]
            ride(str(bonus), "same")
            if "frenzy" in has and a.flags.get("reckless") and not a.flags.get("frenzy"):
                a.flags["frenzy"] = True
                ride(f"{bonus}d6", "same", "Frenzy")
        if opts.get("brutal"):
            a.flags["brutal"] = True
            ride("2d10" if own["barbarian"] >= 17 else "1d10", "same", "Brutal Strike")
            asked_b = opts["brutal"]
            mods: list[Mod]
            until = {"kind": "start", "whose": "source"}
            for effect in asked_b if isinstance(asked_b, list) else [asked_b]:
                if effect == "hamstring":
                    self.lend(a, t, "Hamstrung", [{"k": "speed", "v": -15}], until)
                elif effect == "staggering":
                    mods = [{"k": "dis", "on": "save", "once": True}, {"k": "no_opportunity"}]
                    self.lend(a, t, "Staggered", mods, until)
                elif effect == "sundering":
                    mods = [{"k": "attack_vs", "v": 5, "not_by": a.id}]
                    self.lend(a, t, "Sundered", mods, until)
                else:
                    self.shove(t, a, 15)
        if self.natural == 20 and "boon-of-irresistible-offense" in has:  # Overwhelming Strike
            ride(str(a.abilities[sheet.get("overwhelming", "str")]), "same", "Overwhelming Strike")
        finesse = "Finesse" in atk.get("props", "") or (weapon and atk["kind"] == "ranged")
        if own.get("rogue") and finesse and not a.flags.get("sneak"):
            near = any(
                x.id != a.id and x.up and self.gap(x, t) <= 5 and not self.any(x, OUT)
                for x in self.allies(a)
            )
            if adv or (near and self.lean_ >= 0):
                a.flags["sneak"] = True
                n = int(ch.class_row("rogue", own["rogue"])["sneak"].split("d")[0])
                n -= self._cunning(a, t, opts, own["rogue"], n)
                ride(f"{n}d6", "same", "Sneak Attack")
        if own.get("paladin", 0) >= 11 and weapon and atk["kind"] != "ranged":
            ride("1d8", "radiant")
        if (
            (
                sheet["options"].get("hunters-prey") == "colossus-slayer"
                and "hunters-prey" in has
                and weapon
            )
            and t.hp < t.max_hp
            and not a.flags.get("colossus")
        ):
            a.flags["colossus"] = True
            ride("1d8", "same", "Colossus Slayer")
        strike = sheet["options"].get("blessed-strikes") == "divine-strike" or (
            sheet["options"].get("elemental-fury") == "primal-strike"
        )
        if (
            strike
            and has & {"blessed-strikes", "elemental-fury"}
            and (weapon or (a.form and not act.school))
            and not a.flags.get("divine_strike")
        ):
            a.flags["divine_strike"] = True
            two = has & {"improved-blessed-strikes", "improved-elemental-fury"}
            ride("2d8" if two else "1d8", "radiant" if own.get("cleric") else "cold")
        if (sheet.get("species"), sheet.get("lineage")) == ("goliath", "fire") and a.use_of(
            "giant:fire"
        ):
            a.spend("giant:fire")
            ride("1d10", "fire", "Fire's Burn")
        if sheet.get("lineage") == "frost" and a.use_of("giant:frost"):
            a.spend("giant:frost")
            ride("1d6", "cold", "Frost's Chill")
            self.lend(
                a, t, "Chilled", [{"k": "speed", "v": -10}], {"kind": "start", "whose": "source"}
            )
        if sheet.get("lineage") == "hill" and a.use_of("giant:hill") and grid.SIZE[t.size] <= 2:
            a.spend("giant:hill")
            self.fell(t, a)
        if (
            "lifedrinker" in sheet.get("invocations", [])
            and weapon
            and not a.flags.get("lifedrinker")
        ):
            a.flags["lifedrinker"] = True
            ride("1d6", "necrotic")
        # a smite rides on a melee weapon's hit, for a bonus action and a slot
        smites = [s for s in SMITES if s in ch.castable(sheet)]
        asked = opts.get("smite")
        way = self.wants(a, "smite")
        if (
            smites
            and weapon
            and a.bonus > 0
            and self.current() == a.id  # a Bonus Action is for one's own turn
            and (atk["kind"] != "ranged" or unarmed or asked == "ensnaring-strike")
        ):
            pick = (
                asked
                if asked in smites
                else smites[0]
                if asked or way == "always" or (way == "crit" and crit)
                else ""
            )
            if (pick and pick in ("divine-smite",)) or (pick and asked == pick):
                least = table("spells")[pick]["level"]
                level = self.slot_for(a, pick, opts.get("smite_level") or least)
                if level:
                    self.pay(a, pick, level)
                    a.bonus -= 1
                    s = spell(pick)
                    self.say(f"{a.id} casts {s.name}")
                    if s.concentration:
                        self.hold(a, s, level, [t.id])
                    if s.save:
                        if not self.save(t, s.save["ability"], spell_numbers(a, pick)[0], "magic"):
                            self.apply(s.fail, a, t, s, level=level)
                    for o in s.always:
                        if o["op"] == "damage":
                            ride(self.scaled(o["dice"], s, level), o["type"], s.name)
                            plus = o.get("plus")
                            if plus and t.kind in plus["kinds"]:
                                ride(plus["dice"], o["type"])
                        else:
                            self.apply([o], a, t, s, level=level)
        if "hurl-through-hell" in has and a.use_of("hurl-through-hell"):
            a.spend("hurl-through-hell")
            if not self.save(t, "cha", spell_numbers(a)[0], "magic") and t.kind != "fiend":
                ride("8d10", "psychic", "Hurl Through Hell")
                self.afflict(
                    t,
                    "incapacitated",
                    a,
                    {"kind": "end", "whose": "source"},
                    name="Hurled Through Hell",
                )

    def _cunning(self, a: Body, t: Body, opts: dict[str, Any], level: int, dice: int) -> int:
        """A rogue's Cunning Strike: dice given up for an effect. Returns how many."""
        pick, cost = (
            str(opts.get("cunning", "")),
            {"poison": 1, "trip": 1, "withdraw": 1, "daze": 2, "knock-out": 6, "obscure": 3},
        )
        if level < 5 or pick not in cost or cost[pick] >= dice or (cost[pick] > 1 and level < 14):
            return 0
        a.flags["cunning"] = pick  # it happens once the blow has landed
        return cost[pick]

    def _cunning_effect(self, a: Body, t: Body, pick: str) -> None:
        if pick != "withdraw" and not t.up:
            return
        dc = 8 + a.mod("dex") + a.pb
        if pick == "withdraw":
            a.flags["disengaged"] = True
            a.dash += self.speed(a) // 2
        elif pick == "trip" and grid.SIZE[t.size] <= 2 and not self.save(t, "dex", dc):
            self.fell(t, a)
        elif pick == "poison" and not self.save(t, "con", dc, "poisoned"):
            self.afflict(
                t,
                "poisoned",
                a,
                {"kind": "rounds", "rounds": 10},
                save=("con", dc),
                when="each",
                name="Poison",
            )
        elif pick == "daze" and not self.save(t, "con", dc):
            self.lend(a, t, "Dazed", [{"k": "one_thing"}], {"kind": "end", "whose": "target"})
        elif pick == "knock-out" and not self.save(t, "con", dc):
            self.afflict(
                t,
                "unconscious",
                a,
                {"kind": "rounds", "rounds": 10},
                save=("con", dc),
                when="each",
                on_damage="ends",
                name="Knocked Out",
            )
        elif pick == "obscure" and not self.save(t, "dex", dc):
            self.afflict(t, "blinded", a, {"kind": "end", "whose": "target"}, name="Obscured")

    def _after_weapon(self, a: Body, t: Body, act: Act, opts: dict[str, Any]) -> None:
        atk = act.attack or {}
        mastery = (
            opts.get("mastery")
            if "tactical-master" in a.traits and opts.get("mastery") in ("push", "sap", "slow")
            else atk.get("mastery")
        )
        dc = 8 + a.pb + a.mod(atk.get("ability") or "str")
        if not t.up and mastery != "cleave":
            return
        if mastery == "push" and grid.SIZE[t.size] <= 2:
            self.shove(t, a, 10)
        elif mastery == "sap":
            self.lend(
                a,
                t,
                "Sapped",
                [{"k": "dis", "on": "attack", "once": True}],
                {"kind": "start", "whose": "source"},
            )
        elif mastery == "slow":
            self.lend(
                a,
                t,
                "Slowed",
                [{"k": "speed", "v": -10, "only": "slow"}],
                {"kind": "start", "whose": "source"},
            )
        elif mastery == "topple" and not self.is_(t, "prone") and not self.save(t, "con", dc):
            self.fell(t, a)
        elif mastery == "vex":
            self.lend(
                a,
                t,
                "Vexed",
                [{"k": "adv_vs", "once": True, "by": a.id}],
                {"kind": "end", "whose": "source"},
            )
        elif mastery == "cleave" and not a.flags.get("cleave"):
            near = [
                f
                for f in self.foes(a)
                if f.id != t.id and self.gap(f, t) <= 5 and self.gap(a, f) <= atk["reach"]
            ]
            if near:
                a.flags["cleave"] = True
                bare = act.model_copy(deep=True)
                m = a.mod(atk["ability"])
                if m > 0:
                    bare.hit[0]["dice"] = re.sub(r"[+-]\d+$", "", bare.hit[0]["dice"])
                bare.attack = {**atk, "mastery": ""}
                self.attack(a, near[0], bare)
        monk = ch.levels(a.sheet).get("monk", 0) if a.sheet.get("classes") else 0
        if (
            monk >= 5
            and opts.get("stun", self.wants(a, "stunning-strike"))
            and not a.flags.get("stun")
            and a.use_of("focus")
            and atk["kind"] != "ranged"
        ):
            if not self.is_(t, "stunned") and t.up:
                a.flags["stun"] = True
                a.spend("focus")
                if self.save(t, "con", 8 + a.pb + a.mod("wis")):
                    self.lend(
                        a,
                        t,
                        "Staggered",
                        [{"k": "speed_mult", "v": 0.5}, {"k": "adv_vs", "once": True}],
                        {"kind": "start", "whose": "source"},
                    )
                else:
                    self.afflict(
                        t,
                        "stunned",
                        a,
                        {"kind": "start", "whose": "source"},
                        name="Stunning Strike",
                    )
        if opts.get("flurry") and "open-hand-technique" in a.traits and t.up:
            pick = opts.get("technique", "topple")
            if pick == "push" and not self.save(t, "str", 8 + a.pb + a.mod("wis")):
                self.shove(t, a, 15)
            elif pick == "addle":
                self.lend(
                    a, t, "Addled", [{"k": "no_opportunity"}], {"kind": "start", "whose": "target"}
                )
            elif (
                pick == "topple"
                and not self.is_(t, "prone")
                and not self.save(t, "dex", 8 + a.pb + a.mod("wis"))
            ):
                self.fell(t, a)

    def _answer(self, t: Body, a: Body, spell_only: bool = False) -> None:
        """Reactions to having been hurt by `a`."""
        if not (t.up and a.up and self.can_react(t)) or self.charmed_by(t, a):
            return
        if spell_only and not t.sheet.get("classes"):
            return
        # a reply is no part of the area it answers: its dice are its own
        shared, self.shared = self.shared, None
        self._reply(t, a, spell_only)
        self.shared = shared

    def _reply(self, t: Body, a: Body, spell_only: bool) -> None:
        if t.sheet.get("classes"):
            if (
                self.wants(t, "hellish-rebuke")
                and self.gap(t, a) <= 60
                and (lv := self.slot_for(t, "hellish-rebuke", 1))
            ):
                self.pay(t, "hellish-rebuke", lv)
                t.reaction = False
                self.say(f"{t.id} casts Hellish Rebuke")
                s = spell("hellish-rebuke")
                ok = self.save(a, "dex", spell_numbers(t, s.id)[0], "magic")
                self.apply([{**o, "half": ok} for o in s.fail], t, a, s, level=lv)
            elif spell_only:
                return
            elif "retaliation" in t.traits and self.wants(t, "retaliation") and self.gap(t, a) <= 5:
                t.reaction = False
                self.say(f"{t.id} retaliates")
                self.attack(t, a, self._melee(t) or weapon_act(t, "unarmed"))
            elif (
                self.gap(t, a) <= 60
                and t.sheet.get("lineage") == "storm"
                and t.use_of("giant:storm")
                and self.wants(t, "storms-thunder")
            ):
                t.spend("giant:storm")
                t.reaction = False
                self.hurt(a, [(self.rng.die(8), "thunder")], t, note="Storm's Thunder")
        elif t.monster:
            for r in t.stat.reactions:
                if r.uses and not t.use_of(r.id):
                    continue
                if re.search(r"(?:takes damage|is damaged|hits? (?:it|the))", r.trigger) and (
                    r.save or r.attack or r.always
                ):
                    if any(o["op"] in ("parry", "note") for o in r.ops()):
                        continue
                    t.reaction = False
                    if r.uses:
                        t.spend(r.id)
                    self.say(f"{t.id} answers with {r.name}")
                    self.perform(t, r, [a.id])
                    return

    # --- damage ----------------------------------------------------------------------------

    def scaled(self, expr: str, act: Act | None, level: int) -> str:
        """Dice grown by a higher slot (or by the caster's level, for a cantrip)."""
        if act is None or not act.scale.get("dice") or level <= act.level:
            return expr
        extra = act.scale["dice"]
        n = level - act.level
        if "d" in extra:
            m = re.match(r"(\d+)d(\d+)(.*)$", expr)
            e = re.match(r"(\d+)d(\d+)", extra)
            if m and e and m[2] == e[2]:
                return f"{int(m[1]) + int(e[1]) * n}d{m[2]}{m[3]}"
            return f"{expr}+{int(e[1]) * n}d{e[2]}" if e else expr
        return f"{expr}+{int(extra) * n}"

    def cantrip(self, expr: str, a: Body) -> str:
        n = 1 + (a.level >= 5) + (a.level >= 11) + (a.level >= 17)
        return re.sub(r"^(\d+)d", lambda m: f"{int(m[1]) * n}d", expr)

    def _damage_ops(
        self,
        ops: list[Op],
        a: Body,
        t: Body,
        act: Act,
        crit: bool,
        adv: bool,
        riders: list[tuple[int, str]] | None = None,
        *,
        level: int = 0,
        half: bool = False,
    ) -> int:
        parts: list[tuple[int, str]] = []
        first, nth = True, 0
        marked = any(o.get("s") for o in ops)
        level = level or a.flags.get("casting_level", 0)
        for o in ops:
            if o["op"] != "damage" or o.get("later"):
                continue
            nth += 1
            if (o.get("if_advantage") and not adv) or (
                o.get("if_bloodied") and a.hp * 2 > a.max_hp
            ):
                continue
            if o.get("kind") and o["kind"].rstrip("s") != t.kind:
                continue
            if o.get("size_max") and not self._fits_size(t, o["size_max"]):
                continue
            if o.get("charge") and a.flags.get("charged", 0) < o["charge"]:
                continue
            if (o.get("on_crit") and not crit) or t.kind not in o.get("kinds", [t.kind]):
                continue
            expr = o["dice"]
            if (other := o.get("instead")) and (
                (other.get("if_advantage") and adv)
                or (other.get("if_bloodied") and a.hp * 2 <= a.max_hp)
                or (other.get("if_target_bloodied") and t.hp * 2 <= t.max_hp)
                or (other.get("if_grappled") and t in self.held_by(a))
                or a.flags.get("charged", 0) >= other.get("charge", 9999)
            ):
                expr = other["dice"]
            if act.school:
                expr = self.cantrip(expr, a) if act.level == 0 else expr
                plain = first and not marked and not act.target.get("burst")
                if act.level and (o.get("s") or plain):
                    expr = self.scaled(expr, act, level)
            top = bool(a.flags.get("overchannel")) and bool(act.school)
            low = (
                3
                if o.get("weapon")
                and (act.attack or {}).get("both")
                and (act.attack or {}).get("kind") != "ranged"
                and "great-weapon-fighting" in a.sheet.get("style", [])
                else 0
            )
            shared = self.shared is not None and not crit and (not act.attack or bool(o.get("s")))
            key = f"{act.id}:{nth}:{expr}"  # its place in the act: the same for all it reaches
            if shared and self.shared is not None and key in self.shared:
                n = self.shared[key]
            else:
                n = self.roll(expr, crit=crit, top=top) if not low else self._gwf(expr, crit)
                if act.school and self.empower and not top:
                    n += self._empower(a, expr)
                if o.get("leap") and len(set(self.faces)) < len(self.faces):
                    a.flags["leap"] = True
                if o.get("explode"):
                    n += self._explode_dice(a, act, expr)
                if first and act.school:  # to one damage roll, whoever it falls on
                    n += self._spell_bonus(a, act, self._best_type(t, o))
                if shared and self.shared is not None:
                    self.shared[key] = n
            if o.get("weapon") and "savage-attacker" in a.traits and not a.flags.get("savage"):
                a.flags["savage"] = True
                n = max(n, self.roll(expr, crit=crit))
            if o.get("mod"):
                n += spell_numbers(a, act.id)[2]
            if first:
                n += self.plus(a, "damage", "weapon" if o.get("weapon") else "spell")
            if act.school and self.transmute and o["type"] in TRANSMUTED:
                o = {**o, "type": self.transmute, "types": [self.transmute]}
            kind = self._best_type(t, o)
            if o.get("half"):
                n //= 2
            parts.append((max(0, n), kind))
            first = False
        parts += riders or []
        if not parts:
            return 0
        if half:
            parts = [(n // 2, k) for n, k in parts]
        dust = any(o.get("dust") for o in ops)
        dealt = self.hurt(t, parts, a, crit=crit, magic=bool(act.school), dust=dust)
        gifted = {"blessed-strikes", "improved-blessed-strikes"} <= set(a.traits)
        if dealt and gifted and act.school and act.level == 0:
            if a.sheet["options"].get("blessed-strikes") == "potent-spellcasting":
                near = [x for x in self.allies(a) if x.up and self.gap(a, x) <= 60]
                worst = min(near, key=lambda x: (x.temp, x.hp / x.max_hp), default=a)
                self.give_temp(worst, 2 * a.mod("wis"))
        for o in ops:
            if o.get("drain") and dealt:
                self.mend(a, int(dealt * o["drain"]))
            if o.get("rises") and t.hp <= 0 and t.kind == "humanoid":
                self.say(f"{t.id} will rise as a zombie")
        return dealt

    def _empower(self, a: Body, expr: str) -> int:
        """Empowered Spell: the worst damage dice again, up to the caster's Charisma of them."""
        m = re.match(r"\d+d(\d+)", expr)
        if not m:
            return 0
        sides, more = int(m[1]), 0
        for face in sorted(self.faces)[: self.empower]:
            if face * 2 < sides:
                more += self.rng.die(sides) - face
                self.empower -= 1
        return more

    def _explode_dice(self, a: Body, act: Act, expr: str) -> int:
        """Sorcerous Burst: each 8 gives another die, up to the caster's modifier of them."""
        sides, left, more = int(expr.split("d")[1]), spell_numbers(a, act.id)[2], 0
        due = sum(f == sides for f in self.faces)
        while due and left > 0:
            got = self.rng.die(sides)
            due, left, more = due - 1 + (got == sides), left - 1, more + got
        return more

    def _gwf(self, expr: str, crit: bool) -> int:
        m = re.match(r"(\d+)d(\d+)([+-]\d+)?$", expr)
        if not m:
            return self.roll(expr, crit=crit)
        n = int(m[1]) * (2 if crit else 1)
        return sum(max(3, self.rng.die(int(m[2]))) for _ in range(n)) + int(m[3] or 0)

    def _spell_bonus(self, a: Body, act: Act, kind: str) -> int:
        n = 0
        for m in a.passive:
            if m["k"] == "evoker" and act.school == "evocation" and not a.flags.get("evoked"):
                n += m["v"]
                a.flags["evoked"] = True
            if m["k"] == "affinity" and m["type"] == kind and not a.flags.get("affine"):
                n += m["v"]
                a.flags["affine"] = True
        if act.level == 0 and a.sheet.get("options"):
            o = a.sheet["options"]
            if "potent-spellcasting" in (o.get("blessed-strikes"), o.get("elemental-fury")) and set(
                a.traits
            ) & {"blessed-strikes", "elemental-fury"}:
                n += a.mod("wis")
        if act.id == "eldritch-blast" and "agonizing-blast" in a.sheet.get("invocations", []):
            n += a.mod("cha")
        return n

    def _best_type(self, t: Body, o: Op) -> str:
        kinds = o.get("types") or [o["type"]]
        mods = self.mods(t)

        def worth(k: str) -> int:
            if any(m["k"] in ("immune", "absorb") and m["type"] in (k, "all") for m in mods):
                return 0
            if any(m["k"] == "resist" and m["type"] in (k, "all") for m in mods):
                return 1
            if any(m["k"] == "vulnerable" and m["type"] == k for m in mods):
                return 4
            return 3 if any(m["k"] == "regen" and k in m.get("stops", []) for m in mods) else 2

        return str(max(kinds, key=worth))

    def hurt(
        self,
        t: Body,
        parts: list[tuple[int, str]],
        a: Body | None,
        *,
        crit: bool = False,
        magic: bool = False,
        note: str = "",
        dust: bool = False,
        bond: bool = True,
    ) -> int:
        """Damage of one or more types at once, after what the target has against it."""
        self.took = {}
        if t.dead or t.gone:
            return 0
        mods = self.mods(t)
        said, total = [], 0
        took_of: dict[str, int] = {}
        pierce = a is not None and any(m["k"] == "ignore_resist" for m in a.passive)
        kinds: dict[str, int] = {}
        for n, kind in parts:
            kinds[kind] = kinds.get(kind, 0) + n
        rage = self.raging(t)
        # what lessens a blow comes before Resistance does
        open_to = {
            k: n
            for k, n in kinds.items()
            if not any(m["k"] in ("immune", "absorb") and m["type"] in (k, "all") for m in mods)
        }
        whole = sum(open_to.values())
        cut = whole - self._soften(t, a, whole, list(open_to))
        if cut:
            self.say(f"{cut} less")
        for kind in open_to:
            off = min(cut, kinds[kind])
            kinds[kind] -= off
            cut -= off
        for kind, n in kinds.items():
            if any(m["k"] == "absorb" and m["type"] == kind for m in mods):
                self.mend(t, n)
                continue
            if any(m["k"] == "immune" and m["type"] in (kind, "all") for m in mods):
                said.append(f"no {kind} (immune)")
                continue
            physical = kind in ("bludgeoning", "piercing", "slashing")
            soak = next(
                (m for m in mods if m["k"] == "soak" and m.get("type", kind) in (kind, "")), None
            )
            if soak and not t.flags.get("soaked"):
                t.flags["soaked"] = True
                n = max(0, n - self.roll(soak["dice"]))
            strong = any(
                m["k"] == "resist" and m["type"] in (kind, "all") for m in mods
            ) or self.is_(t, "petrified")
            if (strong or (rage and physical)) and not (pierce and physical):
                n //= 2
            if any(m["k"] == "vulnerable" and m["type"] == kind for m in mods):
                n *= 2
            total += n
            took_of[kind] = n
            said.append(f"{n} {kind}")
            for m in t.passive:
                if m["k"] == "regen" and kind in m.get("stops", []):
                    t.flags["no_regen"] = True
        self.say(f"{t.id} takes {', '.join(said) or 'nothing'}{f' ({note})' if note else ''}")
        if total <= 0:
            return 0
        took = total
        if t.temp:
            used = min(t.temp, took)
            t.temp -= used
            took -= used
            if t.form and t.temp == 0 and t.form.get("until_temp"):
                self.revert(t)
        for m in mods:
            if m["k"] == "bond" and bond:
                src = next(
                    (e.source for e in t.effects if any(x["k"] == "bond" for x in e.mods)), ""
                )
                if src in self.st.bodies and src != t.id:
                    self.hurt(
                        self.b(src), [(total, "force")], None, note="Warding Bond", bond=False
                    )
        was_down = t.hp <= 0
        t.hp -= took
        if t.monster and any(o["op"] == "regurgitate" for o in self._ops_of(t)) and a is not None:
            t.flags["belly_hurt"] = t.flags.get("belly_hurt", 0) + (
                took if a.flags.get("swallowed_by") == t.id else 0
            )
        for e in list(t.effects):
            if e.on_damage == "ends":
                self.drop(t, e, "broken by the blow")
            elif e.on_damage == "save" and e.save:
                adv = e.spell == "hideous-laughter"
                if self.save(t, e.save["ability"], e.save["dc"], "magic", adv=adv):
                    self.drop(t, e, "shaken off")
        if was_down:
            t.hp = 0
            t.stable = False
            t.deaths[1] += 2 if crit else 1
            if t.deaths[1] >= 3 or took >= t.max_hp:
                self.die(t)
        elif t.hp <= 0:
            self._drop_to_zero(t, a, -t.hp, set(kinds), crit, total, dust)
            if t.up and t.conc:  # held up at the brink, it was hurt all the same
                self._keep_conc(t, total)
        elif t.conc:
            self._keep_conc(t, total)
        if a is not None and t.team != a.team:
            a.flags["dealt"] = True
        self.took = took_of
        return total

    def _ops_of(self, b: Body) -> list[Op]:
        if not b.monster:
            return []
        stat = b.stat
        return [o for act in (*stat.actions, *stat.bonus, *stat.legendary) for o in act.ops()]

    def _soften(self, t: Body, a: Body | None, total: int, kinds: list[str]) -> int:
        """Reactions that lessen a blow."""
        if total <= 0 or a is None or not self.can_react(t) or not t.sheet.get("classes"):
            return total
        own = ch.levels(t.sheet)
        from_attack = t.flags.pop("hit_by", "") == a.id
        physical = [k for k in kinds if k in ("bludgeoning", "piercing", "slashing")]
        if (
            own.get("monk", 0) >= 3
            and from_attack
            and self.wants(t, "deflect-attacks")
            and (physical or own["monk"] >= 13)
        ):
            t.reaction = False
            cut = self.rng.die(10) + t.mod("dex") + own["monk"]
            self.say(f"{t.id} deflects {min(cut, total)}")
            left = max(0, total - cut)
            if left == 0 and t.use_of("focus") and self.gap(t, a) <= (60 if self.ranged else 5):
                t.spend("focus")
                die = ch.class_row("monk", own["monk"])["die"]
                if not self.save(a, "dex", 8 + t.pb + t.mod("wis")):
                    kind = physical[0] if physical and own["monk"] < 13 else kinds[0]
                    self.hurt(
                        a,
                        [(self.roll(f"2{die[1:]}") + t.mod("dex"), kind)],
                        t,
                        note="deflected",
                    )
            return left
        if (
            own.get("rogue", 0) >= 5
            and from_attack
            and self.wants(t, "uncanny-dodge")
            and self.sees(t, a)
        ):
            t.reaction = False
            self.say(f"{t.id} rolls with it (Uncanny Dodge)")
            return total // 2
        if (
            t.sheet.get("lineage") == "stone"
            and t.use_of("giant:stone")
            and self.wants(t, "stones-endurance")
        ):
            t.reaction = False
            t.spend("giant:stone")
            cut = self.rng.die(12) + t.mod("con")
            self.say(f"{t.id} endures {cut}")
            return max(0, total - cut)
        if own.get("ranger", 0) >= 15 and self.wants(t, "superior-defense"):
            t.reaction = False
            return total // 2
        return total

    def _keep_conc(self, t: Body, total: int) -> None:
        if t.conc["spell"] == "hunters-mark" and any(m["k"] == "steady_mark" for m in t.passive):
            return
        adv, dis = self.lean(t, "concentration")
        adv = adv or bool(t.conc.get("steady"))  # an Extended Spell
        if not self.save(t, "con", min(30, max(10, total // 2)), "concentration", adv=adv, dis=dis):
            self.break_conc(t)

    def _drop_to_zero(
        self,
        t: Body,
        a: Body | None,
        over: int,
        kinds: set[str],
        crit: bool,
        total: int,
        dust: bool,
    ) -> None:
        t.hp = 0
        for e in t.effects:
            if any(m["k"] == "death_ward" for m in e.mods):
                self.drop(t, e, "spent")
                t.hp = 1
                self.say(f"{t.id} is held at the brink (Death Ward)")
                return
        if t.form:
            self.revert(t)
            if t.hp > 0:
                return
        if (
            any(m["k"] == "undead_fortitude" for m in t.passive)
            and not crit
            and "radiant" not in kinds
        ) and self.save(t, "con", 5 + total):
            t.hp = 1
            return
        if t.sheet.get("classes") and over < t.max_hp:
            if t.use_of("relentless-endurance"):
                t.spend("relentless-endurance")
                t.hp = 1
                self.say(f"{t.id} won't fall (Relentless Endurance)")
                return
            if "relentless-rage" in t.traits and self.raging(t):
                dc = 10 + 5 * int(t.flags.get("relentless", 0))
                t.flags["relentless"] = int(t.flags.get("relentless", 0)) + 1
                if self.save(t, "con", dc):
                    t.hp = min(t.max_hp, 2 * ch.levels(t.sheet)["barbarian"])
                    return
        if t.conc:
            self.break_conc(t)
        if rage := self.eff(t, "Rage"):
            self.drop(t, rage, "ends")
        if self.gentle == t.id and over < t.max_hp:
            t.hp, t.out = 1, True
            self._let_go(t)
            self.say(f"{t.id} is knocked out")
            return
        for x in self.alive():  # its own kill, or another's within 10 feet of it
            if a is None or a.team == t.team or "dark-ones-blessing" not in x.traits:
                continue
            if x.id == a.id or (x.team == a.team and self.gap(x, t) <= 10):
                self.give_temp(x, max(1, x.mod("cha") + ch.levels(x.sheet)["warlock"]))
        self._let_go(t)
        if t.is_pc or (t.sheet.get("classes") and not t.summoner):
            if over >= t.max_hp or dust:
                self.die(t)
            else:
                t.stable, t.deaths = False, [0, 0]
                self.say(f"{t.id} falls unconscious")
                self.fell(t, a or t)
        else:
            self.die(t)

    def die(self, t: Body) -> None:
        t.dead, t.hp = True, 0
        self.say(f"{t.id} {'is destroyed' if t.kind in _UNLIVING else 'falls'}")
        if t.conc:
            self.break_conc(t)
        self._let_go(t)
        for m in t.passive:
            if m["k"] == "aura" and m["when"] == "dies" and self.depth < 3:
                self.depth += 1
                self._aura(t, m)
                self.depth -= 1
        for b in self.st.bodies.values():
            if b.summoner == t.id and not b.summon.get("lasting"):
                b.gone = True

    def slay(self, t: Body) -> None:
        """Killed outright, with no damage: only a Death Ward stands in the way."""
        ward = next((e for e in t.effects if any(m["k"] == "death_ward" for m in e.mods)), None)
        if ward:
            self.drop(t, ward, "spent")
        else:
            self.die(t)

    def _let_go(self, t: Body) -> None:
        """What `t` holds on others ends when it can't hold it."""
        for b in self.st.bodies.values():
            if b.flags.get("swallowed_by") == t.id:
                b.flags.pop("swallowed_by")
                b.pos = self.free_near(t.pos, b)
            for e in list(b.effects):
                if e.source == t.id and {"grappled", "swallowed", "attached"} & {*e.conditions}:
                    self.drop(b, e, "")

    def mend(self, t: Body, n: int) -> int:
        if t.dead or t.gone or n <= 0 or any(m["k"] == "no_heal" for m in self.mods(t)):
            return 0
        got = min(n, t.max_hp - t.hp)
        if got > 0:
            if t.hp <= 0:
                t.deaths, t.stable = [0, 0], False
                self.say(f"{t.id} comes round")
            t.hp += got
            self.say(f"{t.id} regains {got}")
        return got

    def give_temp(self, t: Body, n: int) -> None:
        if n > t.temp:
            t.temp = n
            self.say(f"{t.id} has {n} temporary hit points")

    # --- lasting effects -------------------------------------------------------------------

    def _ends(self, until: Op, src: Body, t: Body) -> tuple[dict[str, Any], int]:
        kind = until.get("kind", "")
        if kind in ("start", "end"):
            who = src if until.get("whose") == "source" else t
            now = self.current()
            return {"edge": kind, "who": who.id, "skip": kind == "end" and now == who.id}, 0
        if kind == "turn":
            return {"edge": "end", "who": self.current() or t.id}, 0
        if kind == "rounds":
            return {}, int(until["rounds"])
        return {}, 0

    def lend(self, src: Body, t: Body, name: str, mods: list[Mod], until: Op, **more: Any) -> Eff:
        ends, rounds = self._ends(until, src, t)
        # lent again, it starts again; the conditions the same spell gives stand beside it
        t.effects = [
            e for e in t.effects if e.conditions or not (e.name == name and e.source == src.id)
        ]
        e = Eff(
            id=self.next_id(),
            name=name,
            source=src.id,
            mods=[dict(m) for m in mods],
            ends=ends,
            rounds=rounds,
            **more,
        )
        t.effects.append(e)
        return e

    def afflict(
        self,
        t: Body,
        condition: str,
        src: Body,
        until: Op,
        *,
        name: str = "",
        save: tuple[str, int] | None = None,
        when: str = "",
        **more: Any,
    ) -> Eff | None:
        if self.immune_to(t, condition):
            self.say(f"{t.id} can't be {condition}")
            return None
        if condition == "exhaustion":
            t.exhaustion += 1
            return None
        if condition == "prone" and self.is_(t, "prone"):
            return None
        ends, rounds = self._ends(until, src, t)
        if condition == "grappled":
            until = {}
        e = Eff(
            id=self.next_id(),
            name=name or condition.title(),
            source=src.id,
            conditions=[condition],
            ends=ends,
            rounds=rounds,
            save={"ability": save[0], "dc": save[1]} if save else None,
            when=when,
            **more,
        )
        if condition == "grappled":
            e.escape = {**(e.escape or {}), "reach": max(5, self.gap(src, t))}
        t.effects.append(e)
        self.say(f"{t.id} is {condition}")
        if condition in OUT:
            if t.conc:
                self.break_conc(t)
            rage = self.eff(t, "Rage")
            if rage and (condition == "unconscious" or "persistent-rage" not in t.traits):
                self.drop(t, rage, "burns out")
            if t.form and not t.form.get("until_temp") and "casts" not in t.form:  # Wild Shape
                temp = t.temp
                self.revert(t)
                t.temp = temp
            self.loosen()
        if condition == "unconscious":
            self.fell(t, src)  # and prone it stays when it wakes
        return e

    def held_by(self, b: Body) -> list[Body]:
        """Whom it has in its grip (a spell's grip is the spell's)."""
        return [
            o
            for o in self.st.bodies.values()
            if any("grappled" in e.conditions and e.source == b.id and not e.spell
                   for e in o.effects)
        ]  # fmt: skip

    def loosen(self) -> None:
        """Ends every grapple whose grappler can't hold on, or is no longer near enough."""
        for t in self.st.bodies.values():
            for e in list(t.effects):
                if "grappled" not in e.conditions or e.spell or e.source not in self.st.bodies:
                    continue
                src = self.b(e.source)
                if not self.can_act(src) or self.gap(src, t) > (e.escape or {}).get("reach", 5):
                    self.drop(t, e, "breaks")

    def fell(self, t: Body, src: Body) -> None:
        self.afflict(t, "prone", src, {})

    def drop(self, t: Body, e: Eff, why: str) -> None:
        gone = {e.id}
        for x in t.effects:
            if x.link in gone:
                gone.add(x.id)
        t.effects = [x for x in t.effects if x.id not in gone]
        if why:
            self.say(f"{e.name} on {t.id} {why}")
        more = sum(m.get("v", 0) for m in e.mods if m["k"] == "max_hp")
        if more:
            t.max_hp -= more
            t.hp = min(t.hp, t.max_hp)
        if e.spell in ("polymorph", "true-polymorph", "shapechange", "animal-shapes") and t.form:
            self.revert(t)
        if e.name == "Haste" and e.conc:  # a potion's leaves no lethargy
            until = {"kind": "end", "whose": "target"}
            still: list[Mod] = [{"k": "speed_is", "v": 0}]
            if not self.afflict(t, "incapacitated", t, until, name="Lethargy", mods=still):
                self.lend(t, t, "Lethargy", still, until)

    def hold(self, a: Body, act: Act, level: int, targets: list[str], **more: Any) -> None:
        """Starts concentrating on a spell, letting go of the last."""
        if a.conc:
            self.break_conc(a)
        a.conc = {"spell": act.id, "level": level, "targets": targets, "rounds": act.rounds, **more}

    def break_conc(self, a: Body) -> None:
        name = (
            table("spells")[a.conc["spell"]]["name"]
            if a.conc.get("spell") in table("spells")
            else "the spell"
        )
        fuse = a.conc.get("fuse")
        a.conc = {}
        self.say(f"{a.id} loses {name}")
        for b in self.st.bodies.values():
            for e in [e for e in b.effects if e.conc == a.id]:
                if e in b.effects:
                    self.drop(b, e, "")
            if b.summoner == a.id and b.summon.get("conc"):
                b.gone = True
        self.st.zones = [z for z in self.st.zones if z.conc != a.id]
        if fuse:
            self._explode(a, fuse)

    # --- ops -------------------------------------------------------------------------------

    def apply(
        self,
        ops: list[Op],
        a: Body,
        t: Body,
        act: Act,
        *,
        level: int = 0,
        dealt: int = 0,
        half: bool = False,
        dc: int = 0,
    ) -> int:
        """Everything a list of ops does to one target. Returns the damage dealt."""
        if not ops:
            return dealt
        level = level or act.level
        only = next((o["kind"] for o in ops if o["op"] == "only"), "")
        if only and only not in (t.kind, "creature"):
            return dealt
        short = self.short
        dealt = self._damage_ops(ops, a, t, act, False, False, level=level, half=half) or dealt
        last: Eff | None = None
        for o in ops:
            if t.dead or t.gone:
                break
            if o.get("size_max") and not self._fits_size(t, o["size_max"]):
                continue
            if o.get("if_dropped") and t.hp > 0:
                continue
            if o.get("with_advantage") and self.lean_ <= 0:
                continue
            if o.get("margin") and short < o["margin"]:
                continue
            if o.get("later"):
                last = self._later(o, a, t, act, level, last) or last
                continue
            if o.get("charge") and a.flags.get("charged", 0) < o["charge"]:
                continue
            if o.get("kind") and o["kind"].rstrip("s") != t.kind:
                continue
            fn = getattr(self, f"op_{o['op']}", None)
            if fn is not None:
                last = fn(o, a, t, act, level, dealt, last, dc) or last
        return dealt

    def _fits_size(self, t: Body, most: str) -> bool:
        order = list(grid.SIZE)
        return order.index(t.size) <= order.index(most)

    def _dc(self, a: Body, act: Act, dc: int) -> int:
        if dc:
            return dc
        if act.save and act.save.get("dc"):
            return int(act.save["dc"])
        return (
            spell_numbers(a, act.id)[0]
            if act.school or a.sheet.get("classes")
            else 8 + a.pb + max(a.mod("str"), a.mod("dex"))
        )

    def _lasting(self, o: Op, a: Body, act: Act, dc: int) -> dict[str, Any]:
        """What a condition or modifier keeps of the act that made it."""
        ability = o.get("save") or (act.save or {}).get("ability")
        out: dict[str, Any] = {"spell": act.id if act.school else "", "level": act.level}
        if act.concentration:
            out["conc"] = a.id
        if (o.get("save_ends") or o.get("save_on_damage")) and ability:
            out["save"] = {"ability": ability, "dc": self._dc(a, act, dc)}
            out["when"] = o.get("save_ends", "")
        out["then"] = o.get("then", [])
        out["on_damage"] = (
            "ends" if o.get("breaks_on_damage") else "save" if o.get("save_on_damage") else ""
        )
        out["on_act"], out["unseen"] = bool(o.get("breaks_on_act")), bool(o.get("unseen"))
        out["flees"], out["dominated"] = bool(o.get("flees")), bool(o.get("dominated"))
        if o.get("escape"):
            out["escape"] = {"dc": o["escape"], "skill": "athletics"}
        if o.get("destroy"):
            out["escape"] = dict(o["destroy"])
        if o.get("escape_check"):
            out["escape"] = {
                "dc": o["escape_check"].get("dc") or self._dc(a, act, dc),
                "skill": o["escape_check"]["skill"],
            }
        return out

    def op_note(
        self, o: Op, a: Body, t: Body, act: Act, level: int, dealt: int, last: Eff | None, dc: int
    ) -> None:
        """A rule in its own words, for the narrator: said once, and only when it happens."""
        if o["text"] not in self.log:
            self.say(o["text"])

    def op_condition(
        self, o: Op, a: Body, t: Body, act: Act, level: int, dealt: int, last: Eff | None, dc: int
    ) -> Eff | None:
        until = o.get("until") or {}
        more = self._lasting(o, a, act, dc)
        save = more.pop("save", None)
        if until.get("kind") == "duration" and not act.concentration:
            until = {"kind": "rounds", "rounds": act.rounds or 10}
        if o.get("max_rounds") and not until:
            until = {"kind": "rounds", "rounds": o["max_rounds"]}
        if o["name"] == "grappled":
            if held := next(
                (e for e in t.effects if "grappled" in e.conditions and e.source == a.id), None
            ):
                return held
            more["escape"] = more.get("escape") or {
                "dc": 8 + a.pb + a.mod("str"),
                "skill": "athletics",
            }
        if act.zone or not act.school:  # caught again by what already holds them
            t.effects = [
                e
                for e in t.effects
                if not (
                    (e.spell == act.id if act.school else e.name == act.name)
                    and e.source == a.id
                    and o["name"] in e.conditions
                )
            ]
        more["link"] = self._link(until, a, t, last)
        if until.get("kind") in ("grapple", "with_last") and not more["link"]:
            return last  # what it would have lasted as long as never took hold
        got = self.afflict(
            t,
            o["name"],
            a,
            until,
            name=act.name,
            save=(save["ability"], save["dc"]) if save else None,
            **more,
        )
        return got or last

    def _link(self, until: Op, a: Body, t: Body, last: Eff | None) -> int:
        """The effect this one ends with: the grapple, or whatever came just before."""
        if until.get("kind") == "grapple":
            held = (e.id for e in t.effects if "grappled" in e.conditions and e.source == a.id)
            return next(held, 0)
        return last.id if until.get("kind") == "with_last" and last is not None else 0

    def op_mod(
        self, o: Op, a: Body, t: Body, act: Act, level: int, dealt: int, last: Eff | None, dc: int
    ) -> Eff | None:
        if o.get("me"):
            t = a
        until = o.get("until") or {}
        more = self._lasting(o, a, act, dc)
        if until.get("kind") in ("duration", "long", "") and not act.concentration:
            until = (
                {"kind": "rounds", "rounds": act.rounds or 14400}
                if until.get("kind") or not more.get("save")
                else {}
            )
        more["link"] = self._link(until, a, t, last)
        mods, given = [], o["mods"]
        if pick := o.get("pick"):
            usual = o["hostile"] if o.get("hostile") and self.team(t) != self.team(a) else ""
            given = pick.get(self.choice) or pick.get(usual) or next(iter(pick.values()))
        for m in given:
            m = self._chosen(m)
            if m["k"] == "sanctuary":
                m["dc"] = self._dc(a, act, dc)
            if m["k"] == "dis_against_source":
                m["source"] = a.id
            if m["k"] == "temp_each_turn":
                m["v"] = spell_numbers(a, act.id)[2]
            if m["k"] == "tick" and m.get("save"):
                m["dc"] = self._dc(a, act, dc)
            if m["k"] in ("tick", "breath") and act.scale.get("dice"):
                m["dice"] = self.scaled(m["dice"], act, level)
            if m["k"] == "breath":
                m["dc"] = self._dc(a, act, dc)
            if m["k"] in ("attack", "damage") and act.id == "magic-weapon":
                m["v"] = 3 if level >= 6 else 2 if level >= 3 else 1
            mods.append(m)
        got = self.lend(a, t, act.name, mods, until, **more)
        return got

    def _chosen(self, m: Mod) -> Mod:
        """A modifier with the caster's choice in it: a damage type, an ability, a skill."""
        m = dict(m)
        among, by = m.pop("choice", None), m.pop("by", "type")
        if among is None:
            return m
        pick = self.choice if among != "skill" or self.choice in ch.SKILLS else ""
        if pick and (among == "skill" or pick in among):
            m[by] = f"check:{pick}" if by == "on" and m["k"] in ("adv", "dis") else pick
        return m

    def op_rested(
        self, o: Op, a: Body, t: Body, act: Act, level: int, dealt: int, last: Eff | None, dc: int
    ) -> None:
        t.exhaustion = 0

    def op_goodberry(
        self, o: Op, a: Body, t: Body, act: Act, level: int, dealt: int, last: Eff | None, dc: int
    ) -> None:
        pack = a.sheet.setdefault("pack", {})
        pack["goodberry"] = pack.get("goodberry", 0) + o["n"]

    def op_heal(
        self, o: Op, a: Body, t: Body, act: Act, level: int, dealt: int, last: Eff | None, dc: int
    ) -> None:
        expr = self.scaled(o["dice"], act, level)
        top = any(m["k"] == "heal_max" for m in self.mods(t)) or "supreme-healing" in a.traits
        n = self.roll(expr, top=top)
        if o.get("mod"):
            n += spell_numbers(a, act.id)[2]
        if act.level and "disciple-of-life" in a.traits:
            n += 2 + level
        got = self.mend(a if o.get("me") else t, n)
        if got and act.level and t.id != a.id and "blessed-healer" in a.traits:
            if not a.flags.get("blessed"):  # once for each spell
                a.flags["blessed"] = True
                self.mend(a, 2 + level)

    def op_temp(
        self, o: Op, a: Body, t: Body, act: Act, level: int, dealt: int, last: Eff | None, dc: int
    ) -> None:
        n = self.roll(self.scaled(o["dice"], act, level))
        self.give_temp(t, n + (spell_numbers(a, act.id)[2] if o.get("mod") else 0))

    def op_move(
        self, o: Op, a: Body, t: Body, act: Act, level: int, dealt: int, last: Eff | None, dc: int
    ) -> None:
        self.shove(t, a, -o["feet"] if o["way"] == "pull" else o["feet"])

    def op_exhaustion(
        self, o: Op, a: Body, t: Body, act: Act, level: int, dealt: int, last: Eff | None, dc: int
    ) -> None:
        if not self.immune_to(t, "exhaustion"):
            t.exhaustion += o["n"]
            self.say(f"{t.id} has {t.exhaustion} Exhaustion")
            if t.exhaustion >= 6:
                self.die(t)

    def op_max_hp_loss(
        self, o: Op, a: Body, t: Body, act: Act, level: int, dealt: int, last: Eff | None, dc: int
    ) -> None:
        lost = self._of_type(o, dealt)
        t.max_hp = max(1, t.max_hp - lost)
        t.flags["max_lost"] = t.flags.get("max_lost", 0) + lost
        t.hp = min(t.hp, t.max_hp)

    def op_drain(
        self, o: Op, a: Body, t: Body, act: Act, level: int, dealt: int, last: Eff | None, dc: int
    ) -> None:
        self.mend(a, self._of_type(o, dealt))

    def _of_type(self, o: Op, dealt: int) -> int:
        """How much of the blow was of the type the rule names; all of it when it names none."""
        return self.took.get(o["type"], 0) if o.get("type") else dealt

    def op_kill(
        self, o: Op, a: Body, t: Body, act: Act, level: int, dealt: int, last: Eff | None, dc: int
    ) -> None:
        if t.hp <= o["max_hp"]:
            self.slay(t)
        else:
            self.apply(o["else"], a, t, act, level=level)

    def op_if_hp(
        self, o: Op, a: Body, t: Body, act: Act, level: int, dealt: int, last: Eff | None, dc: int
    ) -> None:
        self.apply(o["then"] if t.hp <= o["max"] else o["else"], a, t, act, level=level, dc=dc)

    def op_divine_word(
        self, o: Op, a: Body, t: Body, act: Act, level: int, dealt: int, last: Eff | None, dc: int
    ) -> None:
        if t.kind in ("celestial", "elemental", "fey", "fiend"):
            self.say(f"{t.id} is cast back to its own plane")
            t.gone = True
        elif t.hp <= 20:
            self.slay(t)
        elif t.hp <= 50:
            names, rounds = (
                (("blinded", "deafened", "stunned"), 600)
                if t.hp <= 30
                else (("blinded", "deafened"), 100)
                if t.hp <= 40
                else (("deafened",), 10)
            )
            for c in names:
                self.afflict(t, c, a, {"kind": "rounds", "rounds": rounds}, name=act.name)

    def op_prismatic(
        self, o: Op, a: Body, t: Body, act: Act, level: int, dealt: int, last: Eff | None, dc: int
    ) -> None:
        n = self.rng.die(8)
        for ray in [n] if n < 8 else [self.rng.die(7), self.rng.die(7)]:
            if ray <= 5:
                kind = ("fire", "acid", "lightning", "poison", "cold")[ray - 1]
                self.hurt(t, [(self.roll("12d6") // (2 if o.get("half") else 1), kind)], a,
                          magic=True)  # fmt: skip
            elif o.get("half"):
                continue
            elif ray == 6:
                self.afflict(
                    t,
                    "restrained",
                    a,
                    {},
                    save=("con", self._dc(a, act, dc)),
                    when="three",
                    then=[{"op": "condition", "name": "petrified", "until": {}}],
                    name=act.name,
                )
            else:
                self.afflict(t, "blinded", a, {"kind": "start", "whose": "source"}, name=act.name)

    def op_flee(
        self, o: Op, a: Body, t: Body, act: Act, level: int, dealt: int, last: Eff | None, dc: int
    ) -> None:
        if t.reaction and not self.any(t, OUT):
            t.reaction = False
            self.run_from(t, a, self.speed(t))

    def op_break_conc(
        self, o: Op, a: Body, t: Body, act: Act, level: int, dealt: int, last: Eff | None, dc: int
    ) -> None:
        if t.conc:
            self.break_conc(t)

    def op_cure(
        self, o: Op, a: Body, t: Body, act: Act, level: int, dealt: int, last: Eff | None, dc: int
    ) -> None:
        for e in list(t.effects):
            if set(e.conditions) & set(o["names"]) and e in t.effects:
                self.drop(t, e, "ends")

    def op_cure_one(
        self, o: Op, a: Body, t: Body, act: Act, level: int, dealt: int, last: Eff | None, dc: int
    ) -> None:
        for name in o["names"]:
            e = next((e for e in t.effects if name in e.conditions), None)
            if e:
                self.drop(t, e, "ends")
                return

    def op_restore(
        self, o: Op, a: Body, t: Body, act: Act, level: int, dealt: int, last: Eff | None, dc: int
    ) -> None:
        for name in ("petrified", "charmed", "cursed"):
            e = next((e for e in t.effects if name in e.conditions), None)
            if e:
                self.drop(t, e, "ends")
                return
        if t.flags.get("max_lost"):
            t.max_hp += t.flags.pop("max_lost")
        elif t.exhaustion:
            t.exhaustion -= 1

    def op_heal_full(
        self, o: Op, a: Body, t: Body, act: Act, level: int, dealt: int, last: Eff | None, dc: int
    ) -> None:
        self.mend(t, t.max_hp)

    def op_heal_pool(
        self, o: Op, a: Body, t: Body, act: Act, level: int, dealt: int, last: Eff | None, dc: int
    ) -> None:
        left = a.flags.setdefault("pool", o["n"])
        a.flags["pool"] = left - self.mend(t, min(left, t.max_hp - t.hp))

    def op_max_hp(
        self, o: Op, a: Body, t: Body, act: Act, level: int, dealt: int, last: Eff | None, dc: int
    ) -> None:
        n = (
            self.roll(o["dice"])
            if o.get("dice")
            else o["v"] + act.scale.get("v", 0) * max(0, level - act.level)
        )
        for old in [e for e in t.effects if e.name == act.name]:
            if any(m["k"] == "max_hp" for m in old.mods):
                self.drop(t, old, "")
        self.lend(
            a,
            t,
            act.name,
            [{"k": "max_hp", "v": n}],
            {"kind": "rounds", "rounds": act.rounds or 14400},
            spell=act.id,
            level=level,
        )
        t.max_hp += n
        t.hp += n
        if t.hp == n:
            t.stable, t.deaths = False, [0, 0]

    def op_stabilize(
        self, o: Op, a: Body, t: Body, act: Act, level: int, dealt: int, last: Eff | None, dc: int
    ) -> None:
        if t.hp <= 0:
            t.stable, t.deaths = True, [0, 0]
            self.say(f"{t.id} is stable")

    def op_slay(
        self, o: Op, a: Body, t: Body, act: Act, level: int, dealt: int, last: Eff | None, dc: int
    ) -> None:
        if o.get("falls"):
            t.hp = 0
            self._drop_to_zero(t, a, 0, set(), False, 0, False)
        else:
            self.slay(t)

    def op_dies_at_zero(
        self, o: Op, a: Body, t: Body, act: Act, level: int, dealt: int, last: Eff | None, dc: int
    ) -> None:
        if t.hp <= 0 and not t.dead:
            self.die(t)

    def op_reel(
        self, o: Op, a: Body, t: Body, act: Act, level: int, dealt: int, last: Eff | None, dc: int
    ) -> None:
        for x in self.held_by(a):
            self.shove(x, a, -o["feet"])

    def op_revive(
        self, o: Op, a: Body, t: Body, act: Act, level: int, dealt: int, last: Eff | None, dc: int
    ) -> None:
        return None  # the dead are never `t` here: `cast` handles it

    def op_teleport(
        self, o: Op, a: Body, t: Body, act: Act, level: int, dealt: int, last: Eff | None, dc: int
    ) -> None:
        left = o.get("left") or {}
        near = [b for b in self.alive() if b.id != a.id and self.gap(a, b) <= left.get("feet", -1)]
        self.teleport(a, o["feet"], a.flags.pop("goal", None))
        if near:
            hurt = self.roll(left["dice"])
            for b in near:
                self.hurt(b, [(hurt, left["type"])], a, note=act.name)
        if o.get("attack"):
            self.op_do(
                {"op": "do", "attack": o["attack"], "times": 1}, a, t, act, level, dealt, last, dc
            )

    def op_take(
        self, o: Op, a: Body, t: Body, act: Act, level: int, dealt: int, last: Eff | None, dc: int
    ) -> None:
        for name in o["actions"] if o.get("all") else o["actions"][:1]:
            self.basic(a, name)

    def op_do(
        self, o: Op, a: Body, t: Body, act: Act, level: int, dealt: int, last: Eff | None, dc: int
    ) -> None:
        """Move and strike with something of its own ("moves up to half its Speed, and it makes
        one Rend attack")."""
        foes = self.foes(a)
        if not foes:
            return
        target = t if t.team != a.team and t.up else min(foes, key=lambda f: self.gap(a, f))
        if o.get("move"):
            quiet, a.flags["disengaged"] = (
                a.flags.get("disengaged"),
                bool(o.get("free")) or bool(a.flags.get("disengaged")),
            )
            self.approach(
                a, target, self._attack_named(a, o.get("attack", "")), self.speed(a) * o["move"]
            )
            a.flags["disengaged"] = quiet
        strike = self._attack_named(a, o.get("attack", ""))
        if o.get("attack") is not None and strike:
            for _ in range(o.get("times", 1)):
                if target.up and self.reaches(a, target, strike):
                    self.attack(a, target, strike)

    def _attack_named(self, a: Body, name: str) -> Act | None:
        acts = self.acts_of(a)
        found = [
            x for x in acts if x.attack and (not name or x.name.lower() == name.strip().lower())
        ]
        return found[0] if found else next((x for x in acts if x.attack), None)

    def op_cast(
        self, o: Op, a: Body, t: Body, act: Act, level: int, dealt: int, last: Eff | None, dc: int
    ) -> None:
        from uro_5e.content import slug

        ids = [s for s in map(slug, o["spells"]) if s in table("spells")]
        pick = a.flags.pop("cast_pick", "")
        if ids:
            sid = pick if pick in ids else ids[0]
            s = spell(sid)
            mine = s.target.get("self") or s.target.get("who") == "ally"
            if m := re.search(r"save DC (\d+)", act.text):  # the action's own number
                a.flags["item"] = [int(m[1]), int(m[1]) - 8]
            self.cast(
                a, sid, [a.id if mine else t.id], level=max(s.level, o.get("level", 0)), free=True
            )
            a.flags.pop("item", None)

    def op_swallow(
        self, o: Op, a: Body, t: Body, act: Act, level: int, dealt: int, last: Eff | None, dc: int
    ) -> None:
        if grid.SIZE[t.size] < grid.SIZE[a.size]:
            for e in [e for e in t.effects if "grappled" in e.conditions]:
                self.drop(t, e, "")
            t.flags["swallowed_by"] = a.id
            belly = [x for x in act.ops() if x["op"] == "belly"]
            got = self.lend(a, t, "Swallowed", [], {})
            got.conditions = ["blinded", "restrained", "swallowed"]
            if belly:
                got.mods = [
                    {
                        "k": "tick",
                        "dice": x["dice"],
                        "type": x["type"],
                        "edge": "start",
                        "whose": "source",
                    }
                    for x in belly
                ]
            t.pos = a.pos
            self.say(f"{a.id} swallows {t.id}")

    def op_bleed(
        self, o: Op, a: Body, t: Body, act: Act, level: int, dealt: int, last: Eff | None, dc: int
    ) -> None:
        self.lend(
            a,
            t,
            "Wound",
            [{"k": "tick", "dice": o["dice"], "type": "necrotic", "edge": "start"}],
            {"kind": "rounds", "rounds": 10},
        )

    def op_polymorph(
        self, o: Op, a: Body, t: Body, act: Act, level: int, dealt: int, last: Eff | None, dc: int
    ) -> None:
        most = o.get("max_cr") or (a.level if o.get("own_level") else t.level)
        beasts = [
            r
            for r in rows("monsters")
            if (r["type"] not in ("Construct", "Undead") if o.get("any") else r["type"] == "Beast")
            and cr_value(r["cr"]) <= most
        ]
        want = a.flags.pop("form", "")
        pick = next((r for r in beasts if r["id"] == want), None)
        if pick is None:
            by_cr = sorted(beasts, key=lambda r: (cr_value(r["cr"]), r["hp"]))
            pick = by_cr[-1] if t.team == a.team else by_cr[0]
        self.lend(a, t, act.name, [], {}, spell=act.id, conc=a.id if act.concentration else "")
        kept = bool(o.get("keeps"))
        self.become(t, pick["id"], temp=pick["hp"], until_temp=not kept, keep_mind=kept)
        t.form["casts"] = kept

    def op_extra_turns(
        self, o: Op, a: Body, t: Body, act: Act, level: int, dealt: int, last: Eff | None, dc: int
    ) -> None:
        a.flags["time_stop"] = self.roll(o["dice"])

    def op_dispel(
        self, o: Op, a: Body, t: Body, act: Act, level: int, dealt: int, last: Eff | None, dc: int
    ) -> None:
        m = spell_numbers(a, act.id)[2]
        for e in list(t.effects):
            if (
                e.spell
                and e in t.effects
                and (e.level <= level or self.rng.d20() + m >= 10 + e.level)
            ):
                self.drop(t, e, "is dispelled")
        for z in list(self.st.zones):
            if (
                self.in_zone(t, z)
                and z.spell
                and (z.level <= level or self.rng.d20() + m >= 10 + z.level)
            ):
                self.st.zones.remove(z)
                self.say(f"{z.name} is dispelled")

    # --- shape -----------------------------------------------------------------------------

    def become(
        self,
        t: Body,
        monster_id: str,
        *,
        temp: int = 0,
        until_temp: bool = False,
        keep_mind: bool = False,
    ) -> None:
        if t.form:
            self.revert(t)
        keys = (
            "monster",
            "change",
            "size",
            "ac",
            "speeds",
            "abilities",
            "saves",
            "skills",
            "passive",
            "traits",
            "uses",
            "kind",
        )
        t.form = {k: getattr(t, k) for k in keys} | {"until_temp": until_temp}
        new = from_monster(monster_id, t.id, t.owner, t.team)
        for k in keys:
            if k != "kind":
                setattr(t, k, getattr(new, k))
        if keep_mind:
            old = t.form
            for x in ("int", "wis", "cha"):
                t.abilities[x] = old["abilities"][x]
            t.saves = {
                k: max(v, old["saves"].get(k, v)) if k in ("int", "wis", "cha") else v
                for k, v in t.saves.items()
            }
            t.traits = [*t.traits, *old["traits"]]
            # proficiencies and what its class and species do all the time come along
            was = {k: (v - 10) // 2 for k, v in old["abilities"].items()}
            for k, v in old["saves"].items():
                if v > was[k]:
                    t.saves[k] = max(t.saves[k], t.mod(k) + t.pb)
            t.skills = {
                k: max(t.skills.get(k, -5), t.mod(ab) + v - was[ab])
                for k, v in old["skills"].items()
                for ab in [ch.SKILLS[k]]
            }
            t.passive = [
                *t.passive,
                *[m for m in old["passive"] if m["k"] not in ("ac", "ac_base")],
            ]
        t.pos = self.free_near(t.pos, t)
        self.give_temp(t, temp)
        self.say(f"{t.id} becomes a {new.name}")

    def revert(self, t: Body) -> None:
        old, t.form = t.form, {}
        for k, v in old.items():
            if k not in ("until_temp", "casts"):
                setattr(t, k, v)
        t.temp = 0
        t.effects = [
            e
            for e in t.effects
            if e.spell not in ("polymorph", "true-polymorph", "shapechange", "animal-shapes")
        ]
        self.say(f"{t.id} returns to its own shape")

    # --- moving ----------------------------------------------------------------------------

    def speed(self, b: Body, way: str = "") -> int:
        if any(
            self.is_(b, c)
            for c in ("grappled", "restrained", "paralyzed", "petrified", "stunned", "unconscious")
        ):
            return 0
        # the ground is dry land: a swimmer walks on it, and a burrower stays above it
        base = (
            max(b.speeds.get("walk", 0), b.speeds.get("fly", 0))
            if not way
            else b.speeds.get(way, 0)
        )
        times = 1.0
        once: set[str] = set()
        for m in self.mods(b):
            if m["k"] == "speed_is":
                return int(m["v"])
            if m["k"] == "speed":
                if m.get("only") in once:
                    continue  # the Slow mastery never takes more than 10 feet
                once |= {m["only"]} if m.get("only") else set()
                base += m["v"]
            elif m["k"] == "fly":
                base = max(base, m["v"])
            elif m["k"] == "speed_mult":
                times *= m["v"]
        for z in self.st.zones:
            if z.spec.get("slow") and z.team != b.team and self.in_zone(b, z):
                times *= 0.5
        return max(0, int((base - 5 * b.exhaustion) * times) // 5 * 5)

    def flying(self, b: Body) -> bool:
        return b.speeds.get("fly", 0) > 0 or any(m["k"] == "fly" for m in self.mods(b))

    def left(self, b: Body) -> int:
        speed = self.speed(b)
        if b.flags.get("acted") and self.one_thing(b):
            return 0
        return max(0, int(speed + b.dash - b.moved)) if speed else 0  # a Dash adds to nothing

    def one_thing(self, b: Body) -> bool:
        """Dazed: it moves, or takes an action, or a Bonus Action."""
        return any(m["k"] == "one_thing" for m in self.mods(b))

    def _blocked(self, b: Body) -> Any:
        walls = {tuple(c) for c in self.st.walls}
        for z in self.st.zones:
            if z.spec.get("solid") or (z.spec.get("cage") and not self.in_zone(b, z)):
                walls |= {tuple(c) for c in z.cells}
            if (
                z.spec.get("bars")
                and z.team != b.team
                and b.kind not in z.spec["bars"]
                and not self.in_zone(b, z)
            ):
                src = self.b(z.source)
                walls |= grid.area_cells(z.area, src.pos, src.pos, grid.SIZE[src.size])
        caged = [z for z in self.st.zones if z.spec.get("cage") and self.in_zone(b, z)]
        taken = {
            c
            for o in self.alive()
            if o.id != b.id and self.team(o) != self.team(b) and not self._passable(b, o)
            for c in grid.cells_of(o.pos, grid.SIZE[o.size])
        }
        held = {tuple(c) for z in caged for c in z.cells}
        return lambda c: c in walls or c in taken or bool(held and c not in held)

    def _passable(self, b: Body, o: Body) -> bool:
        """Whether a foe's space can be walked through: it can't act, or it's tiny, or far bigger or
        smaller."""
        order = list(grid.SIZE)
        return (
            self.away(o)
            or self.any(o, OUT)
            or o.size == "tiny"
            or abs(order.index(o.size) - order.index(b.size)) >= 2
        )

    def _cost(self, b: Body) -> Any:
        free = self.flying(b) or any(m["k"] == "free_move" for m in self.mods(b))
        rough = set() if free else {tuple(c) for c in self.st.rough}
        for z in self.st.zones:
            if z.spec.get("difficult") and not any(m["k"] == "free_move" for m in self.mods(b)):
                if z.spec.get("difficult_for") == "enemy" and z.team == b.team:
                    continue
                if z.spec.get("follow"):
                    if z.team != b.team and z.source in self.st.bodies:
                        src = self.b(z.source)
                        rough |= grid.area_cells(z.area, src.pos, src.pos, grid.SIZE[src.size])
                else:
                    rough |= {tuple(c) for c in z.cells}
        order = list(grid.SIZE)
        for o in self.st.bodies.values():
            if o.here and self.team(o) != self.team(b) and o.size != "tiny" and not self.away(o):
                rough |= set(grid.cells_of(o.pos, grid.SIZE[o.size]))
        more = 1 if self.is_(b, "prone") else 0
        if any(
            o.size != "tiny" and order.index(o.size) > order.index(b.size) - 2
            for o in self.held_by(b)
        ):
            more += 1  # dragging someone along
        thick = {
            (c[0], c[1]): z.spec["thick"]
            for z in self.st.zones
            if z.spec.get("thick")
            for c in z.cells
        }
        return lambda c: max(2 if c in rough else 1, thick.get(c, 1)) + more

    def reachable(self, b: Body, feet: float) -> dict[Cell, tuple[float, Cell | None]]:
        blocked, size = self._blocked(b), grid.SIZE[b.size]
        fears = [
            (x.pos, grid.SIZE[x.size], self.gap(b, x))
            for x in self.feared(b)
            if self.cover(b, x) < 99
        ]

        def shut(c: Cell) -> bool:  # no one willingly goes nearer what they fear
            return blocked(c) or any(grid.gap(c, 1, pos, n) < now for pos, n, now in fears)

        return grid.paths(
            b.pos, size, feet, shut if fears else blocked, self._cost(b), self.walls()
        )

    def free_near(self, at: Cell, b: Body) -> Cell:
        walls, taken = self.walls(), self._taken(b)
        n = grid.SIZE[b.size]
        spots = [
            (x, y)
            for x in range(grid.WIDTH)
            for y in range(grid.HEIGHT)
            if all(
                grid.inside(c) and c not in taken and c not in walls
                for c in grid.cells_of((x, y), n)
            )
        ]
        return grid.nearest(spots, at) or at

    def _taken(self, b: Body) -> set[Cell]:
        """Every square someone else is in, the fallen too."""
        return {
            c
            for o in self.st.bodies.values()
            if o.here and o.id != b.id and not self.away(o) and "swallowed_by" not in o.flags
            for c in grid.cells_of(o.pos, grid.SIZE[o.size])
        }

    def _empty(self, b: Body, cell: Cell, taken: set[Cell] | None = None) -> bool:
        taken = self._taken(b) if taken is None else taken
        return not any(c in taken for c in grid.cells_of(cell, grid.SIZE[b.size]))

    def fits(self, b: Body, cell: Cell) -> bool:
        """Whether a body could stand there: on the ground, in no wall, in no one's place."""
        walls = self.walls()
        body = grid.cells_of(cell, grid.SIZE[b.size])
        return all(grid.inside(c) and c not in walls for c in body) and self._empty(b, cell)

    def walk(self, b: Body, to: Cell, feet: float) -> bool:
        """Goes to a square, square by square: what it passes may strike or burn it."""
        seen = self.reachable(b, feet)
        if to not in seen or not self._empty(b, to):
            return False
        for cell in grid.trail(seen, to)[1:]:
            before = b.pos
            if not self._provoke(b, before, cell):
                return False
            cost = seen[cell][0] - seen[before][0] if before in seen else 5
            was = self._standing()
            b.pos = cell
            b.moved += cost
            dragged = self.held_by(b)
            for o in dragged:  # what it drags along
                behind = (o.pos[0] + cell[0] - before[0], o.pos[1] + cell[1] - before[1])
                o.pos = behind if self.fits(o, behind) else self.free_near(before, o)
            self._arrive(was, b, *dragged)
            self.loosen()
            for o in self.st.bodies.values():
                if o.flags.get("swallowed_by") == b.id:
                    o.pos = cell
            if not b.up or self.speed(b) == 0:
                break
        return True

    def _standing(self) -> set[tuple[int, str]]:
        """Who is in which area that stays."""
        bodies = self.st.bodies.values()
        return {(z.id, o.id) for z in self.st.zones for o in bodies if self.in_zone(o, z)}

    def _arrive(self, was: set[tuple[int, str]], *moved: Body) -> None:
        """What comes of having moved, however it was done: areas entered, thorns trodden on, and
        an aura of one's own brought to somebody."""
        for o in moved:
            for z in list(self.st.zones):
                if (z.id, o.id) not in was and self.in_zone(o, z):
                    self.zone_hits(z, o, "enter")
            self._tread(o)
        for z in list(self.st.zones):
            if z.spec.get("follow") and z.source in {o.id for o in moved}:
                for o in self.foes(self.b(z.source)):
                    if self.in_zone(o, z) and (z.id, o.id) not in was:
                        self.zone_hits(z, o, "enter")

    def _tread(self, b: Body) -> None:
        """What a step does by itself: thorns underfoot, and webs left behind."""
        for z in list(self.st.zones):
            if z.spec.get("per_step") and self.in_zone(b, z) and b.here:
                s, src = z.spec["per_step"], self.st.bodies.get(z.source)
                n = self.roll(s["dice"])
                self.hurt(b, [(n, s["type"])], src, magic=True, note=z.name)
            if z.spec.get("within") and not self.in_zone(b, z):
                for e in [e for e in b.effects if e.spell == z.spell and e.source == z.source]:
                    self.drop(b, e, "ends")

    def _provoke(self, b: Body, before: Cell, cell: Cell) -> bool:
        """Opportunity attacks for leaving someone's reach. False when it no longer can move."""
        if b.flags.get("disengaged") or any(m["k"] == "no_provoke" for m in self.mods(b)):
            return True
        n = grid.SIZE[b.size]
        for f in self.foes(b):
            strike = self._melee(f)
            if strike is None or not self.can_react(f, "opportunity") or not self.sees(f, b):
                continue
            if any(m["k"] == "no_opportunity" for m in self.mods(f)) or self.charmed_by(f, b):
                continue
            reach = (strike.attack or {}).get("reach", 5)
            size = grid.SIZE[f.size]
            if grid.gap(f.pos, size, before, n) <= reach < grid.gap(f.pos, size, cell, n):
                f.reaction = False
                self.say(f"{f.id} strikes as {b.id} moves away")
                if b.sheet.get("options", {}).get("defensive-tactics") == "escape-the-horde":
                    strike = strike.model_copy(deep=True)
                    strike.attack = {**(strike.attack or {}), "hampered": True}
                self.attack(f, b, strike)
                if not b.up or self.speed(b) == 0:
                    return False
        return True

    def _melee(self, b: Body) -> Act | None:
        if b.sheet.get("classes") and not b.form:
            w = b.sheet.get("wielded") or "unarmed"
            act = weapon_act(b, w)
            return act if (act.attack or {})["kind"] != "ranged" else weapon_act(b, "unarmed")
        acts = [x for x in self.acts_of(b) if x.attack and x.attack["kind"] in ("melee", "both")]
        return acts[0] if acts else None

    def reaches(self, a: Body, t: Body, act: Act) -> bool:
        atk = act.attack
        if atk is None:
            far = act.target.get("range", 0) or 5
            return self.gap(a, t) <= far and self.cover(a, t) < 99
        far = max(atk.get("reach", 5) if atk["kind"] != "ranged" else 0, atk.get("long", 0))
        return self.gap(a, t) <= far and self.cover(a, t) < 99

    def approach(self, b: Body, t: Body, act: Act | None, feet: float | None = None) -> bool:
        """Moves only as far as it must to reach `t` with `act`. True when it can."""
        if act is not None and self.reaches(b, t, act):
            near = (
                act.attack is None
                or act.attack["kind"] != "both"
                or self.gap(b, t) <= act.attack["reach"]
            )
            if near or self.left(b) == 0:
                return True
        budget = float(self.left(b) if feet is None else feet)
        if self.is_(b, "prone") and self.speed(b) > 0 and feet is None:
            self.stand(b)
            budget = self.left(b)
        if budget < 5:
            return act is not None and self.reaches(b, t, act)
        seen = self.reachable(b, budget)
        size, tsize = grid.SIZE[b.size], grid.SIZE[t.size]
        atk = (act.attack or {}) if act else {}
        want = atk.get("reach", 5) if not atk or atk["kind"] != "ranged" else atk.get("range", 30)
        if act is not None and act.attack is None:
            want = act.target.get("range", 5) or 5
        origin, taken = b.pos, self._taken(b)
        spots = sorted(
            (c for c in seen if self._empty(b, c, taken)),
            key=lambda c: (max(0, grid.gap(c, size, t.pos, tsize) - want), seen[c][0], c),
        )
        for c in spots[:40]:
            b.pos = c
            clear = self.cover(b, t) < 99
            b.pos = origin
            if clear or grid.gap(c, size, t.pos, tsize) > want:
                if c != origin:
                    start = grid.gap(origin, size, t.pos, tsize)
                    self.walk(b, c, budget)
                    b.flags["charged"] = max(b.flags.get("charged", 0), start - self.gap(b, t))
                break
        return b.up and act is not None and self.reaches(b, t, act)

    def run_from(self, b: Body, t: Body, feet: float) -> None:
        seen = self.reachable(b, feet)
        size, tsize = grid.SIZE[b.size], grid.SIZE[t.size]
        taken = self._taken(b)
        spots = [c for c in seen if self._empty(b, c, taken)]
        far = max(
            spots, key=lambda c: (grid.gap(c, size, t.pos, tsize), -seen[c][0], c), default=b.pos
        )
        if far != b.pos:
            self.walk(b, far, feet)

    def shove(self, t: Body, a: Body, feet: int) -> None:
        """Pushes away from `a` in a straight line, or pulls to it for a negative number."""
        blocked = self._blocked(t)
        size, start = grid.SIZE[t.size], t.pos

        def off() -> Cell:  # from the nearest square of one to the nearest of the other
            n = grid.SIZE[a.size]
            way = []
            for i in (0, 1):
                low, high = t.pos[i] - (a.pos[i] + n - 1), t.pos[i] + size - 1 - a.pos[i]
                way.append(low if low > 0 else high if high < 0 else 0)
            return way[0], way[1]

        dx, dy = off()
        if not dx and not dy:
            dx = 1
        long = max(abs(dx), abs(dy))
        for i in range(1, abs(feet) // 5 + 1):
            if feet < 0:
                if self.gap(a, t) <= 5:
                    break
                x, y = off()
                to = (t.pos[0] - (x > 0) + (x < 0), t.pos[1] - (y > 0) + (y < 0))
            else:
                to = (
                    start[0] + math.floor(dx / long * i + 0.5),
                    start[1] + math.floor(dy / long * i + 0.5),
                )
            if any(
                not grid.inside(c) or blocked(c) for c in grid.cells_of(to, size)
            ) or not self._empty(t, to):
                break
            was = self._standing()
            t.pos = to
            self._arrive(was, t)
            if not t.here:
                break
        if t.pos != start:
            self.say(
                f"{t.id} is {'pulled' if feet < 0 else 'pushed'} {grid.gap(start, 1, t.pos, 1)} ft"
            )
            self.loosen()

    def teleport(self, b: Body, feet: int, to: Cell | None) -> None:
        if to is None:
            foes = self.foes(b)
            held = self.is_(b, "restrained") or self.is_(b, "grappled")
            near = [f for f in foes if self.gap(f, b) <= 5]
            n = feet // 5
            spots = [
                (x, y)
                for x in range(b.pos[0] - n, b.pos[0] + n + 1)
                for y in range(b.pos[1] - n, b.pos[1] + n + 1)
                if grid.inside((x, y)) and self.fits(b, (x, y))
            ]
            if (held or near or b.sheet.get("classes")) and spots and foes:
                to = max(
                    spots,
                    key=lambda c: (min(grid.gap(c, 1, f.pos, grid.SIZE[f.size]) for f in foes), c),
                )
            elif spots and foes:
                to = min(
                    spots,
                    key=lambda c: (min(grid.gap(c, 1, f.pos, grid.SIZE[f.size]) for f in foes), c),
                )
        if to is not None:
            if grid.gap(b.pos, 1, to, 1) > feet or not self.fits(b, to):
                raise Refused(f"that spot is out of reach, walled or taken (up to {feet} feet)")
            was, b.pos = self._standing(), to
            for e in [e for e in b.effects if "grappled" in e.conditions]:
                self.drop(b, e, "")
            self.say(f"{b.id} teleports")
            self.loosen()
            self._arrive(was, b)

    def stand(self, b: Body) -> bool:
        cost = self.speed(b) // 2
        if not self.is_(b, "prone") or self.speed(b) == 0 or self.left(b) < cost:
            return False
        if any("incapacitated" in e.conditions and e.spell == "hideous-laughter"
               for e in b.effects):  # fmt: skip
            return False
        b.effects = [e for e in b.effects if "prone" not in e.conditions]
        b.moved += cost
        self.say(f"{b.id} stands up")
        return True

    # --- zones -----------------------------------------------------------------------------

    def zone_hits(self, z: Zone, b: Body, why: str) -> None:
        """What a zone does to one creature, when it does."""
        if not b.here or b.out or self.away(b) or z not in self.st.zones or self.depth > 6:
            return
        if b.flags.get("swallowed_by"):
            return  # nothing outside reaches it there
        if why not in z.spec.get("on", []) and why != "forced":
            return
        friend = self.team(b) == z.team
        if friend and z.spec.get("allies") and z.act:
            if b.id not in z.touched:
                z.touched.append(b.id)
                self.apply(z.spec["allies"], self.b(z.source), b, z.act, level=z.level)
            return
        if z.who == "enemy" and friend:
            return
        if b.id in z.touched:
            return
        src, act = self.st.bodies.get(z.source), z.act
        if src is None or act is None:
            return
        if z.spec.get("one") and any(
            e.spell == z.spell for o in self.st.bodies.values() for e in o.effects
        ):
            return
        z.touched.append(b.id)
        self.depth += 1
        self.say(f"{z.name}:")
        surely = why != "cast" and z.spec.get("no_save_after")
        ok = not surely and bool(act.save) and self.save(b, act.save["ability"], z.dc, "magic")  # type: ignore[index]
        n = 0
        if not ok:
            n = self.apply(act.fail, src, b, act, level=z.level, dc=z.dc)
        elif any(o["op"] == "half" for o in act.success):
            n = self._damage_ops(
                [o for o in act.fail if o["op"] == "damage"],
                src,
                b,
                act,
                False,
                False,
                level=z.level,
                half=True,
            )
        z.dealt += n
        self.depth -= 1
        if z.spec.get("pool") and z.dealt >= z.spec["pool"] and z in self.st.zones:
            self.st.zones.remove(z)

    def covered(
        self, a: Body, area: dict[str, Any], spot: Cell, mine: bool, along: Cell | None = None
    ) -> tuple[set[Cell], list[Cell]]:
        """The squares an area reaches and where it comes from. It doesn't pass through walls."""
        size = grid.SIZE[a.size]
        if mine:
            cells = grid.area_cells(area, a.pos, spot, size)
            src = grid.cells_of(a.pos, size)
        elif area["shape"] == "line":
            return grid.across(area, a.pos, spot, along) - self.walls(), [spot]
        else:
            cells, src = grid.area_cells(area, spot, spot), [spot]
        walls = self.walls()
        if walls:
            cells = {
                c
                for c in cells
                if c not in walls and any(not any(x in walls for x in grid.line(o, c)) for o in src)
            }
        return cells, src

    def centre(self, a: Body, act: Act, t: Body, level: int = 0) -> Cell:
        """Where to put an area meant for someone: on them, or off to a side when that would catch
        the caster or a friend and the side still reaches them."""
        area = dict(act.target.get("area") or {})
        placed = area.get("shape") in ("sphere", "cylinder", "cube")
        if not placed or act.target.get("origin") == "self" or act.target.get("who") == "ally":
            return t.pos
        if t.id == a.id or self.chooses(act):
            return t.pos
        area["size"] += act.scale.get("size", 0) * max(0, level - act.level)
        there = [b for b in self.st.bodies.values() if b.here and not self.away(b)]
        ours = [b for b in there if self.team(b) == self.team(a) and not self.exempt(b, act)]
        theirs = [b for b in there if self.team(b) != self.team(a) and b.up]
        reach = max(5, act.target.get("range", 60)) + self.farther(a, act)
        walls = self.walls()

        def within(b: Body, cells: set[Cell]) -> bool:
            return any(c in cells for c in grid.cells_of(b.pos, grid.SIZE[b.size]))

        def cost(c: Cell) -> tuple[int, int, int, Cell]:
            cells = self.covered(a, area, c, False)[0]
            if not within(t, cells):
                return (999, 0, 0, c)
            bad = sum(3 if b.id == a.id else 1 for b in ours if within(b, cells))
            off = max(abs(c[0] - t.pos[0]), abs(c[1] - t.pos[1]))
            return (bad, -sum(within(b, cells) for b in theirs), off, c)

        here = cost(t.pos)
        if here[0] in (0, 999):
            return t.pos
        n = max(1, int(area["size"]) // (10 if area["shape"] == "cube" else 5))
        spots = {
            (t.pos[0] + dx * far, t.pos[1] + dy * far)
            for dx in (-1, 0, 1)
            for dy in (-1, 0, 1)
            for far in {n, max(1, round(n * 0.7)), max(1, n // 2)}
        }
        mine = grid.cells_of(a.pos, grid.SIZE[a.size])
        fair = [
            c
            for c in spots
            if grid.inside(c)
            and c not in walls
            and grid.gap(a.pos, grid.SIZE[a.size], c, 1) <= reach
            and any(not any(x in walls for x in grid.line(o, c)) for o in mine)
        ]
        return min([here, *(cost(c) for c in fair)])[3]

    def caught(
        self, a: Body, area: dict[str, Any], spot: Cell, mine: bool, along: Cell | None = None
    ) -> list[Body]:
        """Everyone in an area, the dying too. The maker of one that starts at itself isn't."""
        cells, self.burst = self.covered(a, area, spot, mine, along)
        return [
            b
            for b in self.st.bodies.values()
            if b.here
            and not self.away(b)
            and not self.parted(a, b)
            and not b.flags.get("swallowed_by")
            and not (mine and b.id == a.id)
            and any(c in cells for c in grid.cells_of(b.pos, grid.SIZE[b.size]))
        ]

    def lay(
        self, a: Body, act: Act, level: int, at: Cell, toward: Cell, along: Cell | None = None
    ) -> Zone:
        spec = dict(act.zone or {})
        area = dict(act.target.get("area") or {"shape": "sphere", "size": 5})
        if act.scale.get("size") and level > act.level:
            area["size"] += act.scale["size"] * (level - act.level)
        cells = (
            []
            if spec.get("follow")
            else sorted(self.covered(a, area, toward, act.target.get("origin") == "self", along)[0])
        )
        if area["shape"] == "line" and spec.get("margin"):  # the hot side is the far one
            spec["side"] = [at[0] - a.pos[0], at[1] - a.pos[1]]
        rounds = spec.get("rounds") or act.rounds or 10
        z = Zone(
            id=self.next_id(),
            name=act.name,
            spell=act.id,
            source=a.id,
            team=self.team(a),
            level=level,
            dc=self._dc(a, act, 0),
            cells=cells,
            at=at,
            spec=spec,
            area=area,
            who=act.target.get("who", "any"),
            act=act,
            rounds=rounds,
            conc=a.id if act.concentration else "",
            choice=self.choice,
        )
        self.st.zones.append(z)
        if spec.get("solid"):  # whoever stood there is pushed to one side
            for b in self.alive():
                if self.in_zone(b, z):
                    b.pos = self.free_near(b.pos, b)
        return z

    def _drift(self, z: Zone, feet: int, away: Cell) -> None:
        dx, dy = z.at[0] - away[0], z.at[1] - away[1]
        n = max(abs(dx), abs(dy)) or 1
        step = (round(dx / n * feet / 5) or (1 if not dy else 0), round(dy / n * feet / 5))
        self.move_zone(z, (z.at[0] + step[0], z.at[1] + step[1]))

    def move_zone(self, z: Zone, to: Cell) -> None:
        dx, dy = to[0] - z.at[0], to[1] - z.at[1]
        if z.spec.get("ram"):  # only who stands where it comes to rest
            z.at = to
            z.cells = [c for c in ((c[0] + dx, c[1] + dy) for c in z.cells) if grid.inside(c)]
            for b in self.st.bodies.values():
                if to in grid.cells_of(b.pos, grid.SIZE[b.size]):
                    self.zone_hits(z, b, "forced")
            return
        before = {b.id for b in self.st.bodies.values() if self.in_zone(b, z)}
        z.at = to
        z.cells = [c for c in ((c[0] + dx, c[1] + dy) for c in z.cells) if grid.inside(c)]
        shared, self.shared = self.shared, {}
        for b in list(self.st.bodies.values()):
            if b.id not in before and self.in_zone(b, z):
                self.zone_hits(z, b, "enter")
        self.shared = shared

    # --- slots -----------------------------------------------------------------------------

    def slot_for(self, b: Body, spell_id: str, least: int) -> int | None:
        """The slot level a spell would be cast with, None when it can't be. A free casting (a
        species' or a class's) counts as its own level."""
        if any(m["k"] in ("no_magic", "no_spells") for m in self.mods(b)) or self.silenced(
            b, spell_id
        ):
            return None
        if not b.sheet.get("classes"):
            return None
        if spell_id not in ch.castable(b.sheet):
            return None
        # a changed shape can't cast, unless it is a high druid's Wild Shape (Beast Spells)
        if b.form and not b.form.get("casts"):
            if b.form.get("until_temp") or ch.levels(b.sheet).get("druid", 0) < 18:
                return None
        own = table("spells")[spell_id]["level"]
        if own == 0:
            return 0
        least = max(least, own)
        if spell_id in b.sheet.get("arcana", []):
            return int(own) if b.use_of(f"arcanum-{own}") else None
        if least == own and spell_id in ch.mastered(b.sheet):
            return int(own)
        if least == own and (b.use_of(f"free:{spell_id}") or self._for_nothing(b, spell_id)):
            return int(own)
        if b.flags.get("leveled") and self.current() == b.id:
            return None  # one slot a turn, reactions and smites with the rest
        slots = b.sheet["slots"]
        for level in range(least, 10):
            if slots.get(str(level), 0) > 0:
                return level
        _n, pact_level = ch.pact(b.sheet)
        if b.sheet.get("pact", 0) > 0 and pact_level >= own:
            return int(pact_level)
        return None

    def _for_nothing(self, b: Body, spell_id: str) -> bool:
        """Fiendish Vigor's False Life, and a druid's one Circle spell a day."""
        if spell_id == "false-life" and "fiendish-vigor" in b.sheet.get("invocations", []):
            return True
        return bool(b.use_of("circle-casting")) and spell_id in ch.circle_spells(b.sheet)

    def hushed(self, b: Body) -> bool:
        return any(z.spec.get("antimagic") and self.in_zone(b, z) for z in self.st.zones)

    def silenced(self, b: Body, spell_id: str) -> bool:
        if self.hushed(b):
            return True
        voiced = "V" in table("spells")[spell_id]["components"].split("(")[0]
        return voiced and any(z.spec.get("silent") and self.in_zone(b, z) for z in self.st.zones)

    def pay(self, b: Body, spell_id: str, level: int) -> None:
        own = table("spells")[spell_id]["level"]
        if own == 0:
            return
        b.flags.pop("paid", None)
        if spell_id in b.sheet.get("arcana", []):
            b.spend(f"arcanum-{own}")
            return
        if level == own and spell_id in ch.mastered(b.sheet):
            return
        if b.use_of(f"free:{spell_id}") and level == own:
            b.spend(f"free:{spell_id}")
            return
        if level == own and self._for_nothing(b, spell_id):
            if spell_id != "false-life":
                b.spend("circle-casting")
            return
        if "boon-of-spell-recall" in b.traits and level <= 4 and self.rng.die(4) == level:
            return
        if self.current() == b.id:
            b.flags["leveled"] = True
        slots = b.sheet["slots"]
        if slots.get(str(level), 0) > 0:
            slots[str(level)] -= 1
            b.flags["paid"] = str(level)
        elif b.sheet.get("pact", 0) > 0:
            b.sheet["pact"] -= 1
            b.flags["paid"] = "pact"

    # --- casting ---------------------------------------------------------------------------

    def cast(
        self,
        a: Body,
        spell_id: str,
        targets: list[str],
        *,
        level: int = 0,
        at: Cell | None = None,
        free: bool = False,
        opts: dict[str, Any] | None = None,
    ) -> None:
        """A spell, once it's paid for."""
        opts = opts or {}
        act = spell(spell_id)
        if opts.get("unheld"):  # a potion's spell: nobody concentrates on it
            act = act.model_copy(update={"concentration": False})
        self.burst = None
        level = max(level, act.level)
        a.flags["casting_level"] = level
        self.say(f"{a.id} casts {act.name}" + (f" (level {level})" if level > act.level else ""))
        self._reveal(a)
        meta = opts.get("metamagic", [])
        self.empower = max(1, a.mod("cha")) if "empowered" in meta else 0
        self.seeking = "seeking" in meta
        pick = str(opts.get("choice") or "")
        self.transmute = ""
        if "transmuted" in meta:
            self.transmute = pick if pick in TRANSMUTED else "thunder"
        if "extended" in meta and act.rounds >= 10:
            act = act.model_copy(update={"rounds": min(14400, act.rounds * 2)})
        for key in ("evoked", "affine", "blessed"):  # once for each spell
            a.flags.pop(key, None)
        if free:
            a.flags.pop("paid", None)
        if "subtle" not in opts.get("metamagic", []) and self._countered(a, act, level):
            return
        self.choice = str(opts.get("choice") or "")
        if opts.get("form"):
            a.flags["form"] = opts["form"]
        if act.target.get("again") and act.target.get("first") is False:
            self.hold_or_keep(a, act, level, [], again=True)
            return

        # a globe keeps lesser spells out
        def shut(b: Body) -> bool:
            return any(
                (
                    z.spec.get("globe", -1) + (z.level - 6 if z.spec.get("globe") else 0) >= level
                    or z.spec.get("antimagic")
                )
                and self.in_zone(b, z)
                and not self.in_zone(a, z)
                for z in self.st.zones
                if z.spec.get("globe") or z.spec.get("antimagic")
            )

        if act.target.get("summon"):
            self.hold_or_keep(a, act, level, [])
            self.summon(a, act, level, opts)
            return
        fuse = act.target.get("fuse")
        area = act.target.get("area")
        spot = at or (self.centre(a, act, self.b(targets[0]), level) if targets else a.pos)
        if fuse:
            self.hold(
                a, act, level, [], fuse={"at": spot, "dice": 0, "level": level, "spell": act.id}
            )
            return
        if act.concentration or act.target.get("again"):
            self.hold_or_keep(a, act, level, targets, again=bool(act.target.get("again")), at=spot)
        if act.zone:
            self_origin = act.target.get("origin") == "self"
            z = self.lay(
                a,
                act,
                level,
                a.pos if self_origin or act.zone.get("follow") else spot,
                spot,
                opts.get("along"),
            )
            shared, self.shared = self.shared, {}
            for b in [b for b in self.st.bodies.values() if b.here]:
                if self.in_zone(b, z) and not shut(b):
                    self.zone_hits(z, b, "cast")
            self.shared = shared
            if act.zone.get("on") or not (act.fail or act.always):
                return
        if (area and not act.zone) or (area and act.zone and not act.zone.get("on")):
            chosen = self.in_area(a, act, spot, opts, level)
            for t in targets[1 : act.target.get("points", 1)]:  # Meteor Swarm's other meteors
                for b in self.in_area(a, act, self.b(t).pos, opts, level):
                    chosen += [b] if b.id not in {x.id for x in chosen} else []
        else:
            chosen = [self.b(t) for t in targets if t in self.st.bodies]
        chosen = [b for b in chosen if not shut(b)]
        if act.target.get("self") and not chosen:
            chosen = [a]
        if any(o["op"] == "revive" for o in act.always):
            for b in chosen:
                if b.dead:
                    b.dead, b.hp, b.deaths = False, 1, [0, 0]
                    self.say(f"{b.id} lives again")
            return
        if a.flags.get("goal") is None and at is not None:
            a.flags["goal"] = at
        self._resolve(a, act, chosen, level, opts)
        self.empower, self.seeking, self.transmute = 0, False, ""
        if "extended" in meta and a.conc.get("spell") == act.id:
            a.conc["steady"] = True
        if (
            a.conc.get("spell") == act.id
            and act.save
            and not (act.zone or act.target.get("again"))
            and not any(e.conc == a.id for b in self.st.bodies.values() for e in b.effects)
        ):
            a.conc = {}  # it took no hold on anyone: there is nothing to keep up
        a.flags.pop("goal", None)
        a.flags.pop("pool", None)
        a.flags.pop("overchannel", None)

    def hold_or_keep(
        self,
        a: Body,
        act: Act,
        level: int,
        targets: list[str],
        *,
        again: bool = False,
        at: Cell | None = None,
    ) -> None:
        if act.concentration:
            self.hold(
                a,
                act,
                level,
                targets,
                **({"again": act.target.get("again"), "at": at} if again else {}),
            )
        elif again:
            a.flags["again"] = {
                "spell": act.id,
                "level": level,
                "cost": act.target.get("again"),
                "rounds": act.rounds,
            }
        if again:
            keep = a.conc if act.concentration else a.flags["again"]
            keep |= {"turn": a.flags.get("turns", 0), "on": targets, "at": at}

    def in_area(
        self, a: Body, act: Act, spot: Cell, opts: dict[str, Any], level: int = 0
    ) -> list[Body]:
        area = dict(act.target["area"])
        area["size"] += act.scale.get("size", 0) * max(0, level - act.level)
        mine = act.target.get("origin") == "self" or area["shape"] == "emanation"
        got = self.caught(a, area, spot, mine, opts.get("along"))
        if self.chooses(act):
            got = [b for b in got if self.team(b) != self.team(a)]
        spare: list[str] = []
        if "careful" in opts.get("metamagic", []):
            mine_ = [b.id for b in got if self.team(b) == self.team(a) and b.id != a.id]
            spare = mine_[: max(1, a.mod("cha"))]
        if "sculpt-spells" in a.traits and act.school == "evocation":
            near = [b.id for b in got if self.team(b) == self.team(a) and b.id != a.id]
            spare = [*spare, *near[: 1 + max(level, act.level)]]
        got = [b for b in got if b.id not in spare]
        if act.target.get("count"):
            got = got[: act.target["count"]]
        return got

    def chooses(self, act: Act) -> bool:
        """Whether a spell's area spares friends. "Each creature" catches them too: only one that
        lets its caster choose the creatures leaves them out."""
        if act.target.get("who", "any") != "enemy" or act.target.get("open"):
            return False
        words = (
            r"creatures? (?:\w+ ){0,3}of your choice|creatures? you choose|you (?:can )?designate"
        )
        return act.cost == "none" or bool(re.search(words, act.text))

    def _resolve(
        self, a: Body, act: Act, chosen: list[Body], level: int, opts: dict[str, Any]
    ) -> None:
        dc, bonus, _ = spell_numbers(a, act.id)
        meta = opts.get("metamagic", [])
        burst = self.burst  # a death on the way may set off another
        if not act.target.get("area") and not act.attack:  # an attack meets a Sanctuary by itself
            chosen = [t for t in chosen if not self._sheltered(a, t)]
        if act.target.get("weapon"):  # True Strike: a weapon's attack with the casting ability
            w = weapon_act(a, a.sheet.get("wielded") or "unarmed")
            ability = ch.castable(a.sheet).get(act.id, "cha")
            shift = a.mod(ability) - a.mod((w.attack or {}).get("ability", "str"))
            w.attack = {**(w.attack or {}), "bonus": w.attack["bonus"] + max(0, shift)}  # type: ignore[index]
            w.hit[0] = {
                **w.hit[0],
                "dice": w.hit[0]["dice"] + (f"+{shift}" if shift > 0 else ""),
                "types": [w.hit[0]["type"], "radiant"],
            }
            extra = (a.level >= 5) + (a.level >= 11) + (a.level >= 17)
            if extra:
                w.hit.append({"op": "damage", "dice": f"{extra}d6", "type": "radiant"})
            for t in chosen[:1]:
                self.attack(a, t, w)
            return
        if act.attack:
            n = act.attacks + act.scale.get("attacks", 0) * max(0, level - act.level)
            if act.target.get("beams"):
                n = 1 + (a.level >= 5) + (a.level >= 11) + (a.level >= 17)
            strike = act.model_copy(update={"attack": {**act.attack, "bonus": bonus}, "always": []})
            if act.target.get("beams"):
                strike = strike.model_copy(
                    update={"level": 1, "scale": {}}
                )  # its beams grow, not its dice
            if more := self.farther(a, act):
                strike.attack["range"] += more  # type: ignore[index]
            if sorcerous(a, act.id):
                strike.attack["advantage"] = True  # type: ignore[index]
            pool = [t for t in chosen if t.up] or []
            if any(o.get("leap") for o in act.hit):
                self._leap(a, pool, strike, level)
                return
            for i in range(n):
                live = [t for t in pool if t.up] or [
                    f for f in self.foes(a) if self.reaches(a, f, strike)
                ]
                if not live:
                    break
                t = live[i % len(live)]
                if (
                    self.attack(a, t, strike)
                    and act.id == "eldritch-blast"
                    and (
                        "repelling-blast" in a.sheet.get("invocations", [])
                        and grid.SIZE[t.size] <= 2
                    )
                ):
                    self.shove(t, a, 10)
            return
        if act.id == "magic-missile":
            plus = self._spell_bonus(a, act, "force")
            n = act.attacks + max(0, level - act.level)
            live = [t for t in chosen if t.up]
            share: dict[str, int] = {}
            for i in range(n):
                if live:
                    share[live[i % len(live)].id] = share.get(live[i % len(live)].id, 0) + 1
            for tid, darts in share.items():
                t = self.b(tid)
                if any(e.name == "Shield" for e in t.effects) or self._shield(t):
                    self.say(f"{t.id}'s Shield stops the darts")
                    continue
                total = sum(self.roll("1d4+1") for _ in range(darts)) + plus
                plus = 0  # on one of its damage rolls
                self.hurt(t, [(total, "force")], a, magic=True)
                self._answer(t, a, spell_only=True)
            return
        shared, self.shared = self.shared, {}
        for t in chosen:
            if act.target.get("kinds") and t.kind not in act.target["kinds"]:
                self.say(f"{act.name} has no hold on {t.id}")
                continue
            if act.always:
                self.apply(act.always, a, t, act, level=level, dc=dc)
            if not act.save or not (act.fail or act.success):
                continue
            hostile = self.team(t) != self.team(a)
            if not hostile and act.target.get("willing"):
                self.apply(act.fail, a, t, act, level=level, dc=dc)
                continue
            if t.kind in act.target.get("auto_ok", []):
                ok = True
            elif t.kind in act.target.get("auto_fail", []):
                ok = False
            elif act.id == "sleep" and (
                self.immune_to(t, "exhaustion") or any(m["k"] == "no_sleep" for m in self.mods(t))
            ):
                ok = True
            else:
                ability = act.save["ability"]
                cover = (
                    0
                    if ability != "dex" or act.target.get("no_cover")
                    else self.cover_from(burst, t)
                    if burst
                    else self.cover(a, t)
                )
                conditions = [o["name"] for o in act.fail if o["op"] == "condition"]
                ok = self.save(
                    t,
                    ability,
                    dc - (cover if cover < 99 else 0),
                    "magic",
                    *conditions,
                    adv=bool(act.target.get("fighting_adv")) and hostile,
                    dis=t.kind in act.target.get("dis_kinds", [])
                    or ("heightened" in meta and t is chosen[0]),
                )
            before = t.hp
            self._saved(a, t, act, ok, level, dc)
            if t.hp < before:
                self._answer(t, a, spell_only=True)
        self.shared = shared

    def farther(self, a: Body, act: Act) -> int:
        """Eldritch Spear: the blast reaches 30 feet more for each warlock level."""
        spear = act.id == "eldritch-blast" and "eldritch-spear" in a.sheet.get("invocations", [])
        return 30 * ch.levels(a.sheet).get("warlock", 0) if spear else 0

    def _sheltered(self, a: Body, t: Body) -> bool:
        """A Sanctuary turns a spell aimed at someone aside, unless the caster's will holds."""
        ward = next((m for m in self.mods(t) if m["k"] == "sanctuary"), None)
        if ward is None or self.team(a) == self.team(t):
            return False
        if self.save(a, "wis", ward.get("dc", 13), "magic"):
            return False
        self.say(f"{a.id} can't bring itself to harm {t.id}")
        return True

    def _leap(self, a: Body, pool: list[Body], strike: Act, level: int) -> None:
        """Chromatic Orb: on a double it leaps on, to each creature once."""
        struck: set[str] = set()
        t = pool[0] if pool else None
        for _ in range(1 + max(1, level)):
            if t is None:
                return
            struck.add(t.id)
            a.flags.pop("leap", None)
            hit = self.attack(a, t, strike)
            if not hit or not a.flags.pop("leap", None):
                return
            at = t
            t = next(
                (
                    f
                    for f in sorted(self.foes(a), key=lambda f: (self.gap(at, f), f.id))
                    if f.id not in struck and self.gap(at, f) <= 30
                ),
                None,
            )
            if t is not None:
                self.say(f"the orb leaps to {t.id}")

    def _saved(self, a: Body, t: Body, act: Act, ok: bool, level: int, dc: int) -> int:
        """What a save's outcome does. Returns the damage dealt."""
        half = any(o["op"] == "half" for o in act.success)
        evade = (
            act.save
            and act.save["ability"] == "dex"
            and half
            and any(m["k"] == "evasion" for m in self.mods(t))
            and not self.any(t, OUT)
        )
        damage = [o for o in act.fail if o["op"] == "damage"]
        dealt = 0
        if not ok:
            if evade:
                dealt = self._damage_ops(damage, a, t, act, False, False, level=level, half=True)
                self.apply(
                    [o for o in act.fail if o["op"] != "damage"], a, t, act, level=level, dc=dc
                )
            else:
                dealt = self.apply(act.fail, a, t, act, level=level, dc=dc)
        else:
            if half and not evade:
                dealt = self._damage_ops(
                    [o for o in damage if not o.get("later")],
                    a,
                    t,
                    act,
                    False,
                    False,
                    level=level,
                    half=True,
                )
            elif (
                act.level == 0
                and act.school
                and damage
                and any(m["k"] == "potent" for m in a.passive)
            ):
                dealt = self._damage_ops(damage, a, t, act, False, False, level=level, half=True)
            self.apply([o for o in act.success if o["op"] != "half"], a, t, act, level=level, dc=dc)
        return dealt

    def _countered(self, a: Body, act: Act, level: int) -> bool:
        if act.level == 0:
            return False
        for f in self.foes(a):
            ward = self._protective(f, "Counterspell")
            if ward or "counterspell" in (
                ch.castable(f.sheet)
                if f.sheet.get("classes")
                else f.stat.casting.get("spells", {})
                if f.monster
                else {}
            ):
                if (
                    not self.can_react(f, "counterspell")
                    or self.gap(f, a) > 60
                    or not self.sees(f, a)
                    or level < 2
                ):
                    continue
                if ward:
                    self._protect(f)
                elif f.sheet.get("classes"):
                    lv = self.slot_for(f, "counterspell", 3)
                    if not lv:
                        continue
                    self.pay(f, "counterspell", lv)
                elif f.uses.get("spell:counterspell", 1) <= 0:
                    continue
                elif "spell:counterspell" in f.uses:
                    f.spend("spell:counterspell")
                f.reaction = False
                self.say(f"{f.id} casts Counterspell")
                if not self.save(a, "con", spell_numbers(f, "counterspell")[0], "magic"):
                    self.say(f"{act.name} fizzles")
                    paid = a.flags.pop("paid", None)  # the slot isn't spent after all
                    if paid == "pact":
                        a.sheet["pact"] += 1
                    elif paid:
                        a.sheet["slots"][paid] += 1
                    return True
        return False

    def summon(self, a: Body, act: Act, level: int, opts: dict[str, Any]) -> None:
        from uro_5e.summons import make

        for i, body in enumerate(make(a, act, level, opts)):
            body.id = f"{a.id}#{self.next_id()}"
            body.owner, body.team, body.summoner = a.owner, a.team, a.id
            body.summon.setdefault("conc", act.concentration)
            if body.summon.get("lasting") and i == 0:  # a new steed or familiar for the old
                for old in self.st.bodies.values():
                    if old.summoner == a.id and old.name == body.name:
                        old.gone = True
            body.pos = self.free_near((a.pos[0] + 1 + i, a.pos[1]), body)
            self.st.bodies[body.id] = body
            at = self.st.order.index(a.id) + 1 if a.id in self.st.order else len(self.st.order)
            self.st.order.insert(at, body.id)
            if self.st.turn >= at:
                self.st.turn += 1
            self.say(f"{body.name} appears at {a.id}'s side")

    def _explode(self, a: Body, fuse: dict[str, Any]) -> None:
        act = spell(fuse["spell"])
        grown = act.model_copy(deep=True)
        grown.fail[0]["dice"] = f"{12 + fuse['dice']}d6"
        self.say(f"{act.name} goes off")
        was, self.shared = (self.shared, self.burst), {}
        for b in self.in_area(a, grown, tuple(fuse["at"]), {}):
            ok = self.save(b, "dex", spell_numbers(a, act.id)[0], "magic")
            self._saved(a, b, grown, ok, fuse["level"], 0)
        self.shared, self.burst = was

    # --- a stat block's act ----------------------------------------------------------------

    def acts_of(self, b: Body) -> list[Act]:
        """What a body can do with an action, attacks first."""
        if b.own_acts:
            return b.own_acts
        if b.monster:
            return b.stat.actions
        if b.sheet.get("classes"):
            return [
                weapon_act(b, w)
                for w in dict.fromkeys(
                    [b.sheet.get("wielded") or "unarmed", *b.sheet["weapons"], "unarmed"]
                )
            ]
        return []

    def perform(self, a: Body, act: Act, targets: list[str], at: Cell | None = None) -> None:
        """An act that isn't a spell: an attack roll, a save, or something done."""
        if stages := act.target.get("stages"):  # a roar that changes each time
            n = a.flags.get("stage", 0)
            a.flags["stage"] = n + 1
            act = Act.model_validate(stages[n % len(stages)]).model_copy(update={"name": act.name})
        if act.attack:
            for t in targets[:1]:
                self.attack(a, self.b(t), act)
            return
        chosen = [self.b(t) for t in targets if t in self.st.bodies]
        area = act.target.get("area")
        was = self.shared, self.burst  # an act inside another gives back what it found
        if area:
            spot = at or (chosen[0].pos if chosen else a.pos)
            mine = area["shape"] in ("cone", "line", "emanation", "cube") and not act.target.get(
                "range"
            )
            everyone = act.target.get("who") != "enemy"
            chosen = [
                b
                for b in self.caught(a, area, spot, mine)
                if b.id != a.id and (everyone or self.team(b) != self.team(a))
            ]
        if not chosen:
            chosen = [a]
        if act.save and act.save.get("dc"):
            self.say(f"{a.id} uses {act.name}")
            self.shared, src = {}, self.burst if area else None
            dealt: dict[str, int] = {}
            for b in chosen:
                if b.id == a.id or self.exempt(b, act):
                    continue
                if f"safe:{act.id}:{a.id}" in b.flags:
                    continue
                conditions = [o["name"] for o in act.fail if o["op"] == "condition"]
                dex = act.save["ability"] == "dex"
                cover = 0 if not dex else self.cover_from(src, b) if src else self.cover(a, b)
                ok = (
                    self.save(
                        b,
                        act.save["ability"],
                        act.save["dc"] - (cover if cover < 99 else 0),
                        "magic" if act.school else "",
                        *conditions,
                    )
                    if not self.exempt(b, act, "auto_ok")
                    else True
                )
                if ok and any(o["op"] == "immune_after" for o in act.ops()):
                    b.flags[f"safe:{act.id}:{a.id}"] = True
                dealt[b.id] = self._saved(a, b, act, ok, 0, act.save["dc"])
                self.apply(act.always, a, b, act, dealt=dealt[b.id])
            self.shared, self.burst = was
        else:
            self.say(f"{a.id} uses {act.name}")
            for b in chosen[: act.target.get("count") or 1]:
                self.apply(act.always, a, b, act)
            self.shared, self.burst = was

    def exempt(self, b: Body, act: Act, key: str = "spares") -> bool:
        """Whether a stat block's act passes a kind of creature by ("that isn't an Undead")."""
        what = {b.kind, b.sheet.get("species", "")}
        if b.monster:
            what |= set(re.findall(r"\w+", table("monsters")[b.monster]["kind"].lower()))
        return bool(what & set(act.target.get(key, [])))

    def _aura(self, a: Body, m: Mod) -> None:
        act = Act.model_validate(m["act"])
        self.perform(a, act, [])

    # --- turns -----------------------------------------------------------------------------

    def current(self) -> str | None:
        return self.st.order[self.st.turn] if self.st.order else None

    def _later(
        self, o: Op, a: Body, t: Body, act: Act, level: int, last: Eff | None = None
    ) -> Eff | None:
        dice = self.scaled(o["dice"], act, level) if o.get("s") else o["dice"]
        tick = {
            "k": "tick",
            "dice": dice,
            "type": o["type"],
            "edge": o["later"]["edge"],
            "once": not o["later"].get("every"),
        }
        until: Op = {} if o["later"].get("every") else {"kind": "rounds", "rounds": 3}
        held = o.get("until") or {}
        link = self._link(held, a, t, last)
        if held.get("kind") in ("grapple", "with_last") and not link:
            return None
        if held.get("kind") in ("start", "end", "rounds"):
            until = held
        return self.lend(a, t, f"{act.name} (lingering)", [tick], until, link=link)

    def _ticks(self, who: Body, edge: str) -> None:
        """What burns, bleeds or gnaws at the start or end of someone's turn."""
        for b in list(self.st.bodies.values()):
            for e in list(b.effects):
                if e not in b.effects:
                    continue
                for m in list(e.mods):
                    if m["k"] != "tick" or m["edge"] != edge:
                        continue
                    if (e.source if m.get("whose") == "source" else b.id) != who.id:
                        continue
                    if m.get("fresh_until") == self.st.round:
                        continue
                    src = self.st.bodies.get(e.source)
                    if m.get("save") and edge == "end":
                        if self.save(b, m["save"], m["dc"], "magic"):
                            self.drop(b, e, "ends")
                            break
                    self.hurt(b, [(self.roll(m["dice"]), m["type"])], src, note=e.name)
                    if (
                        m.get("save")
                        and edge == "start"
                        and b.up
                        and self.save(b, m["save"], m["dc"], "magic")
                    ):
                        self.drop(b, e, "ends")
                        break
                    if m.get("once"):
                        self.drop(b, e, "")
                        break

    def begin(self, b: Body) -> None:
        """The start of a turn."""
        if not b.here or b.out:
            return
        if b.hp <= 0:
            for z in self.st.zones:
                z.touched = []
            self._expire(b, "start")  # what it did to others still runs out
            self._age(b)
            self._ticks(b, "start")
            for z in list(self.st.zones):
                if self.in_zone(b, z):
                    self.zone_hits(z, b, "start")
            return
        b.action, b.bonus, b.reaction, b.moved, b.dash = 1, 1, True, 0, 0
        keep = {
            k: v
            for k, v in b.flags.items()
            if k
            in (
                "again",
                "relentless",
                "max_lost",
                "swallowed_by",
                "belly_hurt",
                "inspired",
                "hidden",
                "turns",
                "time_stop",
                "surged_used",
                "no_regen",
                "stage",
            )
            or k.startswith("safe:")
        }
        b.flags = keep
        b.flags["turns"] = b.flags.get("turns", 0) + 1
        for z in self.st.zones:
            z.touched = []
        self._expire(b, "start")
        spoiled = False
        for m in self.mods(b):
            if m["k"] == "regen" and b.hp > 0 and not b.flags.get("no_regen"):
                if not m.get("bloodied") or b.hp * 2 <= b.max_hp:
                    self.mend(b, m["v"])
            if m["k"] == "regen":
                spoiled = True
            if m["k"] == "temp_each_turn":
                self.give_temp(b, m["v"])
            if m["k"] == "haste":
                b.flags["haste"] = True
        if spoiled:
            b.flags.pop("no_regen", None)  # burned, it loses one turn's healing
        self._ticks(b, "start")
        if b.monster:
            stat = b.stat
            b.legendary = stat.legendary_uses
            for act in (*stat.actions, *stat.bonus):
                if act.id in b.spent and act.recharge and self.rng.die(6) >= act.recharge:
                    b.spent.remove(act.id)
        for o in self.foes(b):
            for m in o.passive:
                if m["k"] == "aura" and m["when"] == "start" and b.up:
                    act = Act.model_validate(m["act"])
                    size = (act.target.get("area") or {}).get("size") or act.target.get("range", 5)
                    safe = f"safe:{act.id}:{o.id}" in b.flags or self.exempt(b, act)
                    if self.gap(o, b) <= size and not safe:
                        assert act.save
                        ok = self.save(
                            b,
                            act.save["ability"],
                            act.save["dc"],
                            *[x["name"] for x in act.fail if x["op"] == "condition"],
                        )
                        if ok:
                            b.flags[f"safe:{act.id}:{o.id}"] = True
                        self._saved(o, b, act, ok, 0, act.save["dc"])
        for z in list(self.st.zones):
            if z.source == b.id:
                z.turns += 1
                z.rounds -= 1
                if z.rounds <= 0:
                    self.st.zones.remove(z)
                    continue
                shared, self.shared = self.shared, {}
                if z.spec.get("drift"):
                    self._drift(z, z.spec["drift"], b.pos)
                if "tick" in z.spec.get("on", []):
                    near = [x for x in self.st.bodies.values() if x.here and self.in_zone(x, z)]
                    if z.spec.get("one"):
                        near = [x for x in near if self.team(x) != z.team][:1]
                    for o in near:
                        self.zone_hits(z, o, "tick")
                self.shared = shared
                script = z.spec.get("script", [])
                if script and z.turns < 10:
                    for o in [x for x in self.foes(b) if self.in_zone(x, z)]:
                        self.apply(
                            script[min(z.turns, len(script) - 1)], b, o, z.act or spell(z.spell)
                        )
        for z in list(self.st.zones):
            if self.in_zone(b, z):
                self.zone_hits(z, b, "start")
        if any(m["k"] == "lose_acts" for m in self.mods(b)):
            b.action = b.bonus = 0
        if any(m["k"] == "lose_turn" for m in self.mods(b)):
            b.action = b.bonus = 0
            b.moved = 9999
        if b.is_pc and self.confused(b):
            b.action = b.bonus = 0
            b.moved = 9999
        if "heroic-warrior" in b.traits and not b.sheet.get("inspiration"):
            b.sheet["inspiration"] = True
        if b.conc:
            b.conc["rounds"] -= 1
            if b.conc["rounds"] <= 0:
                self.break_conc(b)
            elif b.conc.get("fuse"):
                b.conc["fuse"]["dice"] += 1

    def _age(self, b: Body) -> None:
        """The areas of someone who has no turns to spend run out all the same."""
        for z in list(self.st.zones):
            if z.source == b.id:
                z.turns, z.rounds = z.turns + 1, z.rounds - 1
                if z.rounds <= 0:
                    self.st.zones.remove(z)

    def confused(self, b: Body) -> bool:
        """Confusion's roll at the start of a turn. True when the turn is lost to it."""
        if not any(m["k"] == "confused" for m in self.mods(b)):
            return False
        n = self.rng.die(10)
        if n <= 6:
            self.say(f"{b.id} is lost in confusion")
            return True
        if n <= 8:
            near = [x for x in self.alive() if x.id != b.id and self.gap(b, x) <= 5]
            strike = self._melee(b)
            if near and strike:
                self.attack(b, self.rng.choice(near), strike)
            return True
        b.bonus = 0
        return False

    def _expire(self, who: Body, edge: str) -> None:
        for b in self.st.bodies.values():
            for e in list(b.effects):
                if e not in b.effects:
                    continue
                if e.ends.get("edge") == edge and e.ends.get("who") == who.id:
                    if e.ends.get("skip"):
                        e.ends["skip"] = False
                        continue
                    self.drop(b, e, "")
                elif edge == "start" and e.rounds and e.source == who.id:
                    e.rounds -= 1
                    if e.rounds <= 0:
                        self.drop(b, e, "wears off")

    def finish(self, b: Body) -> None:
        """The end of a turn: saves to shake things off, what burns, whose turn is next."""
        if b.flags.get("hidden") and self.exposed(b):
            b.flags.pop("hidden")
            self.say(f"{b.id} is in plain sight again")
        b.flags.pop("disengaged", None)  # for the turn it was taken on, and no longer
        if b.here and not b.out:  # the dying burn too
            self._ticks(b, "end")
        if b.up:
            for e in list(b.effects):
                if e.when and e.save and e in b.effects and b.up:
                    if e.unseen and self.cover(b, self.st.bodies.get(e.source, b)) < 99:
                        continue
                    self._shake(b, e)
        if b.here and not b.out:
            for z in list(self.st.zones):
                if b.here and self.in_zone(b, z):
                    self.zone_hits(z, b, "end")
                elif b.here and z.spec.get("margin") and z.who == "any":
                    cells = [tuple(c) for c in z.cells]
                    side = z.spec.get("side", [0, 0])
                    hot = (b.pos[0] - z.at[0]) * side[0] + (b.pos[1] - z.at[1]) * side[1] >= 0
                    if hot and any(grid.gap(b.pos, 1, c, 1) <= z.spec["margin"] for c in cells):  # type: ignore[arg-type]
                        if b.id != z.source and z.act:
                            self._damage_ops(
                                [o for o in z.act.fail if o["op"] == "damage"],
                                self.b(z.source),
                                b,
                                z.act,
                                False,
                                False,
                                level=z.level,
                            )
        if b.up:
            for m in b.passive:
                if m["k"] == "burn_aura":
                    for o in self.foes(b):
                        if self.gap(b, o) <= m["feet"]:
                            self.hurt(
                                o, [(self.roll(m["dice"]), m["type"])], b, note="standing too close"
                            )
                if m["k"] == "aura" and m["when"] == "own_end":
                    self._aura(b, m)
            if any(m["k"] == "blink" for m in self.mods(b)) and self.rng.die(6) >= 4:
                self.lend(
                    b, b, "Blinked away", [{"k": "ethereal"}], {"kind": "start", "whose": "target"}
                )
            if "self-restoration" in b.traits:
                e2 = next(
                    (
                        e
                        for e in b.effects
                        if set(e.conditions) & {"charmed", "frightened", "poisoned"}
                    ),
                    None,
                )
                if e2:
                    self.drop(b, e2, "ends")
        if b.flags.get("belly_hurt"):
            spit = next((o for o in self._ops_of(b) if o["op"] == "regurgitate"), None)
            if (
                spit
                and b.flags["belly_hurt"] >= spit["damage"]
                and not self.save(b, "con", spit["dc"])
            ):
                for t in self.st.bodies.values():
                    if t.flags.get("swallowed_by") == b.id:
                        t.flags.pop("swallowed_by")
                        t.effects = [e for e in t.effects if e.name != "Swallowed"]
                        t.pos = self.free_near(b.pos, t)
                        self.fell(t, b)
            b.flags["belly_hurt"] = 0
        rage = self.eff(b, "Rage")
        if (
            rage
            and "persistent-rage" not in b.traits
            and (
                not (b.flags.get("dealt") or b.flags.get("rage_fed") or b.flags.get("attacked"))
                or b.hp <= 0
            )
        ):
            self.drop(b, rage, "burns out")
        self._expire(b, "end")
        for a in self.alive():
            again = a.flags.get("again")
            if again and a.id == b.id:
                again["rounds"] -= 1
                if again["rounds"] <= 0:
                    a.flags.pop("again")

    def _shake(self, b: Body, e: Eff) -> None:
        assert e.save
        ok = self.save(
            b, e.save["ability"], e.save["dc"], "magic" if e.spell else "", *e.conditions
        )
        if e.when == "three":
            e.tally[0 if ok else 1] += 1
            if e.tally[0] >= 3:
                self.drop(b, e, "ends")
            elif e.tally[1] >= 3 and e.then:
                self._worsen(b, e)
            elif e.tally[1] >= 3:
                e.when = ""  # no more saves: it runs its course
        elif ok:
            self.drop(b, e, "ends")
        elif e.when == "next":
            self._worsen(b, e)

    def _worsen(self, b: Body, e: Eff) -> None:
        src = self.st.bodies.get(e.source, b)
        then = [
            {k: v for k, v in o.items() if k != "save_ends"} if not o.get("save_ends") else o
            for o in e.then
        ]
        act = spell(e.spell).model_copy() if e.spell else Act(id="then", name=e.name)
        if e.save:
            act = act.model_copy(update={"save": dict(e.save)})
        self.drop(b, e, "")
        self.apply(then, src, b, act, level=e.level, dc=(e.save or {}).get("dc", 0))
        e.when = ""

    def death_save(self, b: Body) -> None:
        """A dying character's turn."""
        if b.stable or b.dead:
            return
        adv, dis = self.lean(b, "death")
        roll, dice = self.d20(b, adv, dis)
        good = next((m["v"] for m in b.passive if m["k"] == "death_good"), 20)
        roll = max([roll, *(m["v"] for m in b.passive if m["k"] == "death_floor")])
        bonus = self.plus(b, "save", "death") - 2 * b.exhaustion
        band, way = "success" if roll + bonus >= 10 else "failure", leaning(adv, dis)
        self.show(b, "death save", dice, bonus, 10, band, kept=roll, way=way)
        if roll >= good:
            self.mend(b, 1)
        elif roll == 1:
            b.deaths[1] += 2
        elif roll + bonus >= 10:
            b.deaths[0] += 1
        else:
            b.deaths[1] += 1
        self.say(f"{b.id} death save {roll}: {b.deaths[0]} good, {b.deaths[1]} bad")
        if b.deaths[0] >= 3:
            b.stable, b.deaths = True, [0, 0]
            self.say(f"{b.id} is stable")
        elif b.deaths[1] >= 3:
            self.die(b)

    def advance(self) -> None:
        """On to the next in the order, with the legendary acts between turns."""
        done = self.current()
        for b in self.st.bodies.values():  # "once per turn" means anyone's turn
            for key in PER_TURN:
                b.flags.pop(key, None)
        if done and self.b(done).flags.get("time_stop") and self.b(done).up:
            self.b(done).flags["time_stop"] -= 1
            self.begin(self.b(done))
            return
        for _ in range(len(self.st.order) + 1):
            if self.over():
                return
            self.st.turn += 1
            self.st.taken += 1
            if self.st.turn >= len(self.st.order):
                self.st.turn = 0
                self.st.round += 1
            b = self.b(self.st.order[self.st.turn])
            if done:
                self._legendary(done)
                done = None
            if self.over():
                return
            if (
                not b.here
                or b.out
                or (b.hp <= 0 and (b.stable or not (b.is_pc or b.sheet.get("classes"))))
            ):
                if b.here and not b.out:  # lying there, in whatever there is to lie in
                    self.begin(b)
                    self.finish(b)
                    continue
                self._expire(b, "start")
                self._age(b)
                self._expire(b, "end")
                continue
            self.begin(b)
            if b.up or (b.hp <= 0 and not b.dead):
                return
        return

    def _legendary(self, done: str) -> None:
        for b in self.alive():
            if (
                not b.legendary
                or b.id == done
                or self.any(b, OUT)
                or not b.monster
                or not self.foes(b)
            ):
                continue
            from uro_5e.planner import legendary

            legendary(self, b)

    def teams_up(self) -> set[str]:
        out = set()
        for b in self.st.bodies.values():
            if b.summoner or not b.up:
                continue
            if any(m["k"] == "indifferent" for m in self.mods(b)):
                continue
            out.add(b.team)
        return out

    def over(self) -> bool:
        return len(self.teams_up()) <= 1

    # --- the plain actions -----------------------------------------------------------------

    def basic(self, b: Body, name: str) -> None:
        if name == "dash":
            b.dash += self.speed(b)
            self.say(f"{b.id} dashes")
        elif name == "disengage":
            b.flags["disengaged"] = True
            self.say(f"{b.id} disengages")
        elif name == "dodge":
            b.flags["dodge"] = True
            self.lend(b, b, "Dodge", [], {"kind": "start", "whose": "target"})
            self.say(f"{b.id} dodges")
        elif name == "hide":
            if self.exposed(b):
                self.say(f"{b.id} finds nowhere to hide")
            elif self.check(b, "stealth", 15):
                b.flags["hidden"] = self.total
                self.say(f"{b.id} is hidden")
        elif name == "search":
            for f in [f for f in self.foes(b) if f.flags.get("hidden")]:
                if self.check(b, "perception", int(f.flags["hidden"])):
                    f.flags.pop("hidden")
                    self.say(f"{b.id} finds {f.id}")

    def grapple(self, a: Body, t: Body, how: str) -> None:
        """An Unarmed Strike's other uses: grapple, shove or push."""
        if list(grid.SIZE).index(t.size) > list(grid.SIZE).index(a.size) + 1:
            raise Refused("they are too big for that")
        if how == "grapple":
            if t.id in {x.id for x in self.held_by(a)}:
                raise Refused("you already have them")
            if a.sheet.get("shield") and a.sheet.get("wielded"):
                a.sheet["wielded"] = None  # a free hand, or nothing to hold on with
                self.say(f"{a.id} puts its weapon away")
        best = a.mod("str")
        if ch.levels(a.sheet).get("monk") and not a.form and unburdened(a.sheet):
            best = max(best, a.mod("dex"))
        dc = 8 + a.pb + best
        ability = "str" if t.saves.get("str", 0) >= t.saves.get("dex", 0) else "dex"
        self.say(f"{a.id} tries to {how} {t.id}")
        if self.save(t, ability, dc):
            return
        if how == "grapple":
            self.afflict(
                t, "grappled", a, {}, escape={"dc": dc, "skill": "athletics"}, name="Grapple"
            )
        elif how == "shove":
            self.fell(t, a)
        else:
            self.shove(t, a, 5)

    def escape(self, b: Body) -> None:
        e = next((e for e in b.effects if e.escape), None)
        if e is None or e.escape is None:
            raise Refused("nothing holds you that a check would break")
        if "hp" in e.escape:  # a web or a rope: struck, until it gives
            own = self._melee(b) or self.acts_of(b)[0]
            bonus = (own.attack or {}).get("bonus") or 0
            if self.rng.d20() + bonus >= e.escape["ac"]:
                hurt = sum(self.roll(o["dice"]) for o in own.hit if o["op"] == "damage")
                e.escape = {**e.escape, "hp": e.escape["hp"] - max(1, hurt)}
                self.say(f"{b.id} cuts at what holds it")
            else:
                self.say(f"{b.id} can't cut free")
            if e.escape["hp"] <= 0:
                self.drop(b, e, "is cut")
            return
        skill = e.escape["skill"]
        if (
            skill == "athletics"
            and "grappled" in e.conditions
            and b.skills.get("acrobatics", b.mod("dex")) > b.skills.get("athletics", b.mod("str"))
        ):
            skill = "acrobatics"
        if self.check(b, skill, e.escape["dc"], "escape"):
            self.drop(b, e, "is broken")


def build(encounter_id: str, combatants: list[Any], rng: Rng, config: Any) -> Fight:
    """The fight as it opens: everyone placed, initiative rolled."""
    kind, walls, rough = grid.ground(rng)
    st = Fight(encounter_id=encounter_id, ground=kind, walls=walls, rough=rough)
    teams = list(dict.fromkeys(c.team for c in combatants))
    for c in combatants:
        for body in bodies_for(c):
            st.bodies[body.id] = body
    play = Play(st, rng)
    for side, team in enumerate(teams):
        mine = [b for b in play.st.bodies.values() if b.team == team]
        for i, b in enumerate(mine):
            far = 9 if side % 2 == 0 else 15
            step = (i + 1) // 2 * (1 if i % 2 else -1) * max(2, grid.SIZE[b.size])
            b.pos = (-99, -99)
            b.pos = play.free_near((far, grid.HEIGHT // 2 + step), b)
    rolled: list[tuple[int, int, int, str]] = []
    alike: dict[tuple[str, str], tuple[int, int]] = {}  # identical creatures roll once
    for i, b in enumerate(play.st.bodies.values()):
        key = (b.team, b.monster if not b.is_pc and b.monster else b.id)
        if key not in alike:
            adv, dis = play.lean(b, "initiative")
            roll, _ = play.d20(b, adv, dis)
            alike[key] = (roll + b.init_bonus + play.plus(b, "initiative") - 2 * b.exhaustion, -i)
        b.init, first = alike[key]
        rolled.append((b.init, b.abilities.get("dex", 10), first, b.id))
    order = [r[3] for r in sorted(rolled, key=lambda r: r[:3], reverse=True)]
    play.st.order = [i for i in order if not play.b(i).dead] or order
    play.st.stood = [b.id for b in play.st.bodies.values() if b.up]
    for b in play.st.bodies.values():
        monk = ch.levels(b.sheet).get("monk", 0)
        if b.use_of("uncanny-metabolism") and (
            b.use_of("focus") * 2 <= monk or b.hp * 2 <= b.max_hp
        ):
            b.spend("uncanny-metabolism")
            b.sheet["uses"]["focus"] = monk
            play.mend(b, monk + rng.die(int(ch.class_row("monk", monk)["die"][1:])))
        if monk >= 15 and b.use_of("focus") < 4:  # Perfect Focus
            b.sheet["uses"]["focus"] = 4
        if "superior-inspiration" in b.traits:
            b.sheet["uses"]["bardic-inspiration"] = max(2, b.use_of("bardic-inspiration"))
        if b.use_of("persistent-rage") and b.use_of("rage") == 0:
            b.spend("persistent-rage")
            b.sheet["uses"]["rage"] = ch.resources(b.sheet)["rage"]["max"]
    play.begin(play.b(play.st.order[0]))
    return play.st


def bodies_for(c: Any) -> list[Body]:
    """The bodies one actor brings: itself, or every one of its group."""
    sheet = c.sheet
    if sheet.get("classes"):
        import copy

        body = from_character(copy.deepcopy(sheet), c.actor_id, c.team)
        body.is_pc = c.is_pc
        return [body]
    monster_id = sheet.get("monster", "commoner")
    if monster_id not in table("monsters"):
        monster_id = "commoner"
    change = sheet.get("change") or {}
    out = []
    for i, hp in enumerate(sheet.get("hps") or [sheet.get("hp", 1)]):
        body = from_monster(
            monster_id,
            c.actor_id if i == 0 else f"{c.actor_id}#{i + 1}",
            c.actor_id,
            c.team,
            hp=hp,
            change=change,
        )
        body.is_pc = c.is_pc
        body.uses |= {k: v for k, v in sheet.get("uses", {}).items() if k in body.uses}
        body.sheet = {"kind": "monster", "monster": monster_id, "change": change}
        body.dead = hp <= 0  # beaten before, it is a body on the ground
        out.append(body)
    return out


def attack_count(b: Body) -> int:
    if any(m["k"] == "one_attack" for e in b.effects for m in e.mods):
        return 1
    return attacks_of(b)
