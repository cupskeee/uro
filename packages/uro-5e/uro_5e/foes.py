"""Who a foe is and how much of a match (D-163): a stat block, and what sets this one apart.

Two things are read apart: what someone is (an ogre) and how dangerous (deadly). A world may write
what its own deadly ogre is (`Config.foes`). Where it hasn't, a stranger's block or its numbers
come from the SRD's fight budget for those they face, and a named creature keeps its block with
its numbers moved along the SRD's own run of them. The SRD has no rule for changing a stat block:
that part is ours, worked out from its stat blocks."""

from __future__ import annotations

import copy
import json
import re
from functools import cache
from statistics import median
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from uro_5e.character import SKILLS
from uro_5e.content import Row, cr_value, rows, slug, table

Word = Literal["harmless", "weak", "average", "strong", "deadly"]
WORDS: tuple[Word, ...] = ("harmless", "weak", "average", "strong", "deadly")
ABILITIES = ("str", "dex", "con", "int", "wis", "cha")
# a stranger of each word, when nothing says who they face or a world keeps foes as they are
PEOPLE: dict[str, str] = {
    "harmless": "commoner",
    "weak": "bandit",
    "average": "guard",
    "strong": "warrior-veteran",
    "deadly": "gladiator",
}
# who a strong or deadly stranger may be: people who fight with a weapon in hand, so that the
# block suits whoever the story showed
FIGHTERS = ("guard", "tough", "bandit-captain", "warrior-veteran", "guard-captain", "gladiator")
# how far a word moves a named creature when nobody it faces is known, in challenge ratings
STEPS = {"harmless": -2, "weak": -1, "strong": 1, "deadly": 2}
_PARTS = ("traits", "actions", "bonus_actions", "reactions")


class Feature(BaseModel):
    """Something a creature has: words of the world's own, or an SRD creature's under a new name
    (`like = "berserker/Bloodied Frenzy"`). The engine plays what it can read of the words: an
    action needs an attack roll, a saving throw or another effect put as the SRD puts it."""

    model_config = ConfigDict(extra="forbid")

    name: str = Field(min_length=1, max_length=80)
    text: str = Field("", max_length=1500)
    like: str = Field("", max_length=160)

    @model_validator(mode="after")
    def _found(self) -> Feature:
        if not self.text and not self.like:
            raise ValueError(f"{self.name}: say what it does in `text`, or whose it is in `like`")
        if self.like and _like(self.like) is None:
            raise ValueError(
                f"{self.name}: {self.like!r} isn't a stat block's own; write it as "
                "`creature/Name`, such as `berserker/Bloodied Frenzy`"
            )
        return self


class Change(BaseModel):
    """What sets one apart from its stat block. Numbers are added to the block's, but `hp`, which
    multiplies. `attack` moves attack rolls and the DCs of its saves, `damage` each hit's."""

    model_config = ConfigDict(extra="forbid")

    stat_block: str = Field("", max_length=80, description="another stat block to use instead")
    name: str = Field("", max_length=80)
    looks: str = Field("", max_length=200, description="how it looks, told to the narrator")
    hp: float = Field(1, ge=0.1, le=10)
    ac: int = Field(0, ge=-10, le=10)
    attack: int = Field(0, ge=-10, le=10)
    damage: int = Field(0, ge=-50, le=50)
    speed: int = Field(0, ge=-60, le=60)
    abilities: dict[str, int] = Field(default_factory=dict)
    traits: list[Feature] = Field(default_factory=list, max_length=8)
    actions: list[Feature] = Field(default_factory=list, max_length=8)
    bonus_actions: list[Feature] = Field(default_factory=list, max_length=8)
    reactions: list[Feature] = Field(default_factory=list, max_length=8)
    cr: str = Field("", description="its challenge rating, which sets its XP; left out, the same")

    @field_validator("stat_block")
    @classmethod
    def _known(cls, v: str) -> str:
        return known_block(v) if v else v

    @field_validator("abilities")
    @classmethod
    def _scores(cls, v: dict[str, int]) -> dict[str, int]:
        bad = [k for k, n in v.items() if k not in ABILITIES or not -20 <= n <= 20]
        if bad:
            raise ValueError(f"{', '.join(bad)}: str, dex, con, int, wis or cha, within 20")
        return v

    @field_validator("cr")
    @classmethod
    def _rating(cls, v: str) -> str:
        if v and v not in ladder():
            raise ValueError(f"cr {v!r}: one of {', '.join(ladder())}")
        return v

    @model_validator(mode="after")
    def _played(self) -> Change:
        from uro_5e.compile import compile_action, compile_spellcasting

        for part in ("actions", "bonus_actions"):
            for f in getattr(self, part):
                own = _feature(f)
                # as `compile.monster` tells casting from any other action
                casts = f.name == "Spellcasting" or "casts one of the following" in own["text"]
                if casts and compile_spellcasting(own["text"])["spells"]:
                    continue
                act = compile_action(own)
                if not (act.attack or act.save or any(o["op"] != "note" for o in act.always)):
                    raise ValueError(
                        f"{f.name}: nothing in its text can be played; write it as a stat block "
                        "does (“Melee Attack Roll: +6, reach 5 ft. Hit: 13 (2d8 + 4) Bludgeoning "
                        "damage.”), or make it a trait"
                    )
        return self


class Kind(BaseModel):
    """A kind of foe in this world: its stat block, and what each word makes of it. `average` is
    also the one nobody calls anything."""

    model_config = ConfigDict(extra="forbid")

    stat_block: str = Field("", max_length=80, description="left out: the one by the kind's name")
    harmless: Change | None = None
    weak: Change | None = None
    average: Change | None = None
    strong: Change | None = None
    deadly: Change | None = None

    @field_validator("stat_block")
    @classmethod
    def _known(cls, v: str) -> str:
        return known_block(v) if v else v


def known_block(name: str) -> str:
    if slug(name) not in table("monsters"):
        raise ValueError(f"{name!r}: no stat block by that name")
    return slug(name)


def _like(ref: str) -> Row | None:
    """An SRD creature's own trait or action, by `creature/Name`."""
    who, _, what = ref.partition("/")
    row = table("monsters").get(slug(who), {})
    return next((f for p in _PARTS for f in row.get(p, []) if slug(f["name"]) == slug(what)), None)


def _feature(f: Feature | dict[str, Any]) -> Row:
    """A feature as a stat block writes one. `rule` is the name its rules go by."""
    got = f if isinstance(f, dict) else f.model_dump()
    own = _like(got["like"]) if got.get("like") else None
    return {
        "name": got["name"],
        "rule": own["name"] if own else got["name"],
        "note": own.get("note", "") if own else "",
        "text": own["text"] if own else got.get("text", ""),
    }


# --- the run of numbers in the SRD's stat blocks -----------------------------------------------


@cache
def ladder() -> tuple[str, ...]:
    """Every challenge rating the SRD has a creature of, lowest first."""
    return tuple(sorted({r["cr"] for r in rows("monsters")}, key=cr_value))


@cache
def worth() -> dict[str, int]:
    """The XP of each challenge rating."""
    return {cr: int(median(r["xp"] for r in rows("monsters") if r["cr"] == cr)) for cr in ladder()}


def _hit(row: Row) -> float:
    """The damage of a stat block's best single hit, on average."""
    text = " ".join(a["text"] for a in row.get("actions", []))
    return max((float(n) for n in re.findall(r"Hit: (\d+)", text)), default=0)


def _to_hit(row: Row) -> float:
    text = " ".join(a["text"] for a in row.get("actions", []))
    return max((float(n) for n in re.findall(r"Attack Roll: \+(\d+)", text)), default=0)


@cache
def usual() -> dict[str, tuple[float, float, float, float]]:
    """Hit points, armor class, attack bonus and damage a hit, as they usually are at each
    challenge rating; never lower than at the one before."""
    out: dict[str, tuple[float, float, float, float]] = {}
    last = (1.0, 10.0, 2.0, 1.0)
    for cr in ladder():
        of = [r for r in rows("monsters") if r["cr"] == cr]
        now = (
            median(r["hp"] for r in of),
            median(r["ac"] for r in of),
            median([_to_hit(r) for r in of if _to_hit(r)] or [last[2]]),
            median([_hit(r) for r in of if _hit(r)] or [last[3]]),
        )
        last = tuple(max(a, b) for a, b in zip(now, last, strict=True))  # type: ignore[assignment]
        out[cr] = last
    return out


def moved(monster_id: str, cr: str, own: dict[str, Any] | None = None) -> dict[str, Any]:
    """What takes a stat block's numbers from its own challenge rating to another. `own` is what
    already sets its kind apart in this world: the move starts from there, and keeps it. Not held
    to a `Change`'s limits, which are for authors: a kobold worth a dragon has a dragon's hit
    points, or it isn't worth one."""
    own = own or {}
    row = block(monster_id, own)
    if row["cr"] == cr:
        return own
    a, b = usual()[row["cr"]], usual()[cr]
    hit = _hit(row)
    added = {
        "ac": round(b[1] - a[1]),
        "attack": round(b[2] - a[2]),
        "damage": round(hit * (b[3] / a[3] - 1)),
    }
    numbers = {k: own.get(k, 0) + n for k, n in added.items()}
    hp = round(own.get("hp", 1) * b[0] / a[0], 3)
    kept = {k: v for k, v in own.items() if k not in (*numbers, "hp")}
    return {
        **kept,
        **({"hp": hp} if hp != 1 else {}),
        **{k: n for k, n in numbers.items() if n},
        "cr": cr,
    }


# --- picking ------------------------------------------------------------------------------------


def budget(word: str, facing: list[dict[str, Any]], side: int) -> int | None:
    """What one of `side` foes is worth against those they face, by the SRD's fight budget: a
    strong one's share of a moderate fight, a deadly one's of a high one. A stat block among those
    faced counts for its own XP. None when nobody faced is known."""
    column = {"strong": "moderate", "deadly": "high"}.get(word)
    if column is None or not facing:
        return None
    total = 0
    for sheet in facing:
        level = sum(int(n) for n in (sheet.get("classes") or {}).values())
        if level:
            total += int(table("budget")[str(min(20, level))][column])
        elif sheet.get("monster") in table("monsters"):
            row = block(sheet["monster"], sheet.get("change"))
            total += int(row["xp"]) * max(1, len(sheet.get("hps") or [1]))
    return total // max(1, side) if total else None


def _rung(xp: int) -> str:
    """The highest challenge rating worth no more than that; the lowest when none is."""
    return next((cr for cr in reversed(ladder()) if worth()[cr] <= xp), ladder()[0])


def _along(cr: str, steps: int) -> str:
    at = ladder().index(cr) + steps
    return ladder()[max(0, min(len(ladder()) - 1, at))]


def choose(
    word: str,
    kind: str,
    *,
    kinds: dict[str, Kind],
    levels: str,
    facing: list[dict[str, Any]],
    side: int,
) -> tuple[str, dict[str, Any]]:
    """The stat block of a foe and what sets this one apart from it."""
    share = None if levels == "fixed" else budget(word, facing, side)
    if kind:
        own = kinds.get(kind) or Kind.model_validate({})
        base = own.stat_block or kind
        written: Change | None = getattr(own, word or "average")
        if written is not None:
            change = written.model_dump(exclude_defaults=True)
            return change.pop("stat_block", base), change
        if word in ("", "average"):
            return base, {}
        # a word the world doesn't write starts from what its kind is when nobody calls it anything
        plain = own.average.model_dump(exclude_defaults=True) if own.average else {}
        base = plain.pop("stat_block", base)
        cr = block(base, plain)["cr"]
        if share is None or STEPS[word] < 0:
            return base, moved(base, _along(cr, STEPS[word]), plain)
        # one that is a match for them already needs no more
        return base, moved(base, max(cr, _rung(share), key=cr_value), plain)
    base = PEOPLE.get(word, "commoner")
    if share is None:
        return base, {}
    least = table("monsters")["guard"]["cr"]
    cr = max(_rung(share), least, key=cr_value)
    if levels == "creature":
        fit = [f for f in FIGHTERS if cr_value(table("monsters")[f]["cr"]) <= cr_value(cr)]
        base = fit[-1]
    return base, moved(base, cr)


# --- a changed stat block -----------------------------------------------------------------------


def block(monster_id: str, change: dict[str, Any] | None = None) -> Row:
    """A stat block with what sets this one apart worked into it."""
    if not change:
        return table("monsters")[monster_id]
    return _block(monster_id, key_of(change))


def key_of(change: dict[str, Any] | None) -> str:
    return json.dumps(change, sort_keys=True) if change else ""


def _sum(text: str, more: int) -> str:
    """Every hit's and failed save's first damage in a text, by so much more."""

    def put(m: re.Match[str]) -> str:
        sign = -1 if m["sign"] in ("-", "−") else 1
        flat = sign * int(m["flat"] or 0) + more
        tail = f" {'+' if flat > 0 else '−'} {abs(flat)}" if flat else ""
        return f"{m['lead']}{max(1, int(m['avg']) + more)} ({m['dice']}{tail})"

    return re.sub(
        r"(?P<lead>(?:Hit|Failure): )(?P<avg>\d+) "
        r"\((?P<dice>\d+d\d+)(?: (?P<sign>[+−-]) (?P<flat>\d+))?\)",
        put,
        text,
    )


def _sharper(text: str, more: int) -> str:
    def put(m: re.Match[str]) -> str:
        n = int(m[2].replace("−", "-")) + more
        return f"{m[1]}{n:+d}".replace("-", "−")

    text = re.sub(r"(Attack Roll: )([+−-]\d+)", put, text)
    text = re.sub(r"()([+−-]\d+)(?= to hit with spell attacks)", put, text)
    return re.sub(r"\bDC (\d+)", lambda m: f"DC {max(1, int(m[1]) + more)}", text)


@cache
def _block(monster_id: str, key: str) -> Row:
    change = json.loads(key)
    row = copy.deepcopy(table("monsters")[monster_id])
    row["name"] = change.get("name") or row["name"]
    row["hp"] = max(1, round(row["hp"] * change.get("hp", 1)))
    row["ac"] = max(1, row["ac"] + change.get("ac", 0))
    listed = dict(re.findall(r"([A-Z][\w ]+?) ([+−-]\d+)", row.get("skills", "")))
    skills = {k: int(v.replace("−", "-")) for k, v in listed.items()}
    for ability, n in change.get("abilities", {}).items():
        was = row["abilities"][ability]
        now = row["abilities"][ability] = max(1, min(30, was + n))
        more = (now - 10) // 2 - (was - 10) // 2
        row["saves"][ability] += more
        for name in skills:
            if SKILLS.get(slug(name)) == ability:
                skills[name] += more
        if ability == "dex":
            row["initiative"] += more
    if skills:
        row["skills"] = ", ".join(f"{k} {n:+d}" for k, n in skills.items()).replace("-", "−")
    if faster := change.get("speed", 0):
        row["speed"] = re.sub(
            r"\d+", lambda m: str(max(5, int(m[0]) + faster)), row["speed"], count=1
        )
    for part in (*_PARTS, "legendary_actions"):
        for f in row.get(part, []):
            f["text"] = _sharper(f["text"], change["attack"]) if "attack" in change else f["text"]
            f["text"] = _sum(f["text"], change["damage"]) if "damage" in change else f["text"]
    for part in _PARTS:
        if more_of := change.get(part):
            mine = [_feature({"text": "", "like": ""} | f) for f in more_of]
            named = {slug(f["name"]) for f in mine}
            kept = [f for f in row.get(part, []) if slug(f["name"]) not in named]
            row[part] = [*kept, *mine]
    if cr := change.get("cr"):
        row["cr"], row["xp"] = cr, worth()[cr]
    return row
