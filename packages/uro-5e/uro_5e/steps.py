"""What a player may choose on their character's turn, and doing it.

A turn is a list of steps: move, attack, cast, use a feature, and so on. A client may send them one
at a time (each an action of its own kind) or as one `turn` with `steps`; either way each goes
through `step`, which refuses what the rules don't allow, in words.
"""

from __future__ import annotations

from typing import Any

from uro_core.rulesets.base import ActionSpec

from uro_5e import character as ch
from uro_5e import grid
from uro_5e.bodies import (
    Body,
    armor_class,
    monster_sheet,
    spells_of,
    two_handed,
    unburdened,
    weapon_act,
)
from uro_5e.compile import Act, spell
from uro_5e.compile import monster as stat_of
from uro_5e.content import class_spells, cr_value, table
from uro_5e.fight import SMITES, Play, Refused, attack_count
from uro_5e.items import Item, item

BONUS_USES = (
    "rage",
    "second-wind",
    "lay-on-hands",
    "bardic-inspiration",
    "innate-sorcery",
    "wild-shape",
    "steady-aim",
    "patient-defense",
    "step-of-the-wind",
    "flurry",
    "martial-arts",
    "rage-on",
    "font-of-magic",
    "wholeness-of-body",
    "natures-veil",
    "clouds-jaunt",
    "adrenaline-rush",
    "large-form",
    "draconic-flight",
    "dragon-wings",
    "cunning-dash",
    "cunning-disengage",
    "cunning-hide",
    "intimidating-presence",
    "merge-with-shadows",
    "return-to-form",
)
ACTION_USES = (
    "divine-spark",
    "turn-undead",
    "preserve-life",
    "abjure-foes",
    "lands-aid",
    "tireless",
    "breath-weapon",
    "divine-intervention",
)
MAGIC_USES = {*ACTION_USES, "dragons-breath"} - {"breath-weapon"}  # each a Magic action
BRUTAL = {"forceful": 9, "hamstring": 9, "staggering": 13, "sundering": 13}


# Steps that change how a body may move: `to` is walked after them, and before everything else.
MOVERS = {
    "dash",
    "disengage",
    "use:cunning-dash",
    "use:cunning-disengage",
    "use:quick-dash",
    "use:adrenaline-rush",
    "use:step-of-the-wind",
    "use:patient-defense",
}
_YES = {"nonlethal", "friend", "once", "reckless", "breath", "cure", "overchannel", "stay", "away",
        "end", "stun", "focus"}  # fmt: skip
_WORD = {"weapon", "cunning", "mastery", "technique", "form", "spell", "shape", "choice"}
_NUMBER = {"level": (0, 9), "smite_level": (0, 9), "amount": (1, 1000)}


def options(data: Any) -> dict[str, Any]:
    """What a player sent with a step, each thing of the kind it should be. Anything else is
    refused by name: the engine's own options share this dictionary, so nothing may slip in."""
    if not isinstance(data, dict):
        raise Refused("a step's `data` is an object")
    out: dict[str, Any] = {}
    for key, value in data.items():
        if value is None:
            continue
        if key in _YES:
            good, want = isinstance(value, bool), "true or false"
        elif key in _WORD:
            good, want = isinstance(value, str), "a word"
        elif key == "smite":
            good, want = isinstance(value, bool | str), "a word, or true"
        elif key == "brutal":
            some = value if isinstance(value, list) else [value]
            good = all(isinstance(x, bool) or (isinstance(x, str) and x in BRUTAL) for x in some)
            good, want = good and len(some) <= 2, f"true, or one or two of {', '.join(BRUTAL)}"
        elif key in _NUMBER:
            low, high = _NUMBER[key]
            whole = isinstance(value, int) and not isinstance(value, bool)
            good, want = whole and low <= value <= high, f"a whole number from {low} to {high}"
        elif key in ("to", "at", "along"):
            out[key] = cell(value)
            continue
        elif key in ("targets", "metamagic"):
            value = [value] if isinstance(value, str) else value
            good = isinstance(value, list) and all(isinstance(x, str) for x in value)
            good, want = good and len(value) <= 20, "a list of at most 20 ids"
        else:
            raise Refused(f"a step has no option called {str(key)[:40]!r}")
        if not good:
            raise Refused(f"`{key}` is {want}")
        out[key] = value
    return out


def _charmed(play: Play, b: Body, t: Body) -> None:
    if play.charmed_by(b, t):
        raise Refused("you are Charmed by them")


def _casts_now(play: Play, b: Body) -> bool:
    """Whether it can cast at all, from a slot or from a wand: not in a Rage, nor in armour it
    isn't trained in, nor where no magic works."""
    return not play.hushed(b) and not any(m["k"] in ("no_spells", "no_magic") for m in play.mods(b))


def _unseen(play: Play, b: Body, t: Body) -> bool:
    return bool(t.flags.get("hidden")) and not play.sees(b, t)


def _marks(play: Play, b: Body) -> list[Body]:
    """The foes it may go for, the nearest first: not one in hiding, nor who has Charmed it."""
    some = [f for f in play.foes(b) if not _unseen(play, b, f) and not play.charmed_by(b, f)]
    return sorted(some, key=lambda f: (play.gap(b, f), f.id))


def _holds(b: Body, name: str) -> bool:
    """Whether a lasting magic item is this body's to use now."""
    it = item(name)
    return bool(
        it
        and not b.form
        and name in b.sheet.get("items", [])
        and (not it.attunement or name in b.sheet.get("attuned", []))
    )


def uses_now(play: Play, b: Body) -> dict[str, str]:
    """The features that can be used now: id to "foe", "ally", "self"."""
    out: dict[str, str] = {}
    if b.form.get("until_temp"):  # Polymorph takes them away; Wild Shape doesn't
        return out
    own, has = ch.levels(b.sheet), set(b.traits)
    heavy = (table("armor").get(b.sheet.get("armor") or "") or {}).get("group") == "Heavy"
    if b.bonus > 0:
        if b.use_of("rage") and not play.raging(b) and not heavy:
            out["rage"] = "self"
        if b.use_of("second-wind") and b.hp < b.max_hp:
            out["second-wind"] = "self"
        if b.use_of("lay-on-hands"):
            out["lay-on-hands"] = "ally"
        if b.use_of("bardic-inspiration") and len([x for x in play.allies(b) if x.up]) > 1:
            out["bardic-inspiration"] = "ally"
        if own.get("sorcerer") and (
            b.use_of("innate-sorcery") or (own["sorcerer"] >= 7 and b.use_of("sorcery-points") >= 2)
        ):
            out["innate-sorcery"] = "self"
        if b.use_of("wild-shape") and not b.form:
            out["wild-shape"] = "self"
        if own.get("rogue", 0) >= 2:
            out |= {"cunning-dash": "self", "cunning-disengage": "self", "cunning-hide": "self"}
        if own.get("rogue", 0) >= 3 and b.moved == 0:
            out["steady-aim"] = "self"
        if own.get("monk"):
            if unburdened(b.sheet):
                out["martial-arts"] = "foe"
            if own["monk"] >= 2:
                out |= {"patient-defense": "self", "step-of-the-wind": "self"}
                if b.use_of("focus"):
                    out["flurry"] = "foe"
        for key in (
            "wholeness-of-body",
            "natures-veil",
            "adrenaline-rush",
            "large-form",
            "draconic-flight",
            "dragon-wings",
            "intimidating-presence",
        ):
            if b.use_of(key):
                out[key] = "self"
        if "intimidating-presence" in has and b.use_of("rage"):  # which buys it back
            out["intimidating-presence"] = "self"
        if (
            "wild-resurgence" in has
            and not b.use_of("wild-shape")
            and not b.flags.get("resurged")
            and any(b.sheet["slots"].values())
        ):
            out["wild-resurgence"] = "self"
        if b.form and "wild-shape" in has:
            out["return-to-form"] = "self"
        if play.raging(b) and not b.flags.get("rage_fed"):
            out["rage-on"] = "self"
        if own.get("sorcerer", 0) >= 2 and b.use_of("sorcery-points") >= 2:
            out["font-of-magic"] = "self"
        if b.use_of("giant:cloud"):
            out["clouds-jaunt"] = "self"
        if any(m["k"] == "bonus_dash" for m in play.mods(b)):
            out["quick-dash"] = "self"
    magic = b.action > b.flags.get("surge_left", 0)
    if magic:
        if b.use_of("channel-divinity-cleric"):
            out |= {"divine-spark": "other", "turn-undead": "self"}
            if "preserve-life" in has:
                out["preserve-life"] = "self"
        if b.use_of("channel-divinity-paladin") and "abjure-foes" in has:
            out["abjure-foes"] = "self"
        if "lands-aid" in has and b.use_of("wild-shape"):
            out["lands-aid"] = "foe"
        if b.use_of("tireless"):
            out["tireless"] = "self"
        if b.use_of("divine-intervention"):
            out["divine-intervention"] = "any"
        if any(m["k"] == "breath" for m in play.mods(b)):
            out["dragons-breath"] = "foe"
    if b.action > 0:
        if b.use_of("channel-divinity-paladin") and "sacred-weapon" in has:
            out["sacred-weapon"] = "self"
        if b.use_of("breath-weapon"):
            out["breath-weapon"] = "foe"
    if b.use_of("action-surge") and not b.flags.get("surged"):
        out["action-surge"] = "self"
    if own.get("monk", 0) >= 18 and b.use_of("focus") >= 3 and not play.eff(b, "Superior Defense"):
        out["superior-defense"] = "self"
    if own.get("sorcerer", 0) >= 2 and any(b.sheet["slots"].values()):
        out["spell-to-points"] = "self"
    if own.get("bard", 0) >= 5 and any(b.sheet["slots"].values()):
        if b.use_of("bardic-inspiration") < ch.resources(b.sheet)["bardic-inspiration"]["max"]:
            out["font-of-inspiration"] = "self"
    return out


def legal(play: Play, b: Body) -> list[ActionSpec]:
    """Everything this body may choose now. The first ones are the plainest."""
    magic = b.action > b.flags.get("surge_left", 0)
    foes = [f.id for f in play.foes(b) if not _unseen(play, b, f)]
    allies = [x.id for x in play.allies(b)]
    out: list[ActionSpec] = []
    can = not play.any(
        b, ("incapacitated", "paralyzed", "petrified", "stunned", "unconscious", "banished")
    )
    if not can:
        return []
    if (b.action > 0 or b.flags.get("attacks_left") or b.flags.get("haste")) and foes:
        out.append(ActionSpec(kind="attack", targets=foes))
    if (b.form or b.own_acts or not b.sheet.get("classes")) and b.action > 0:
        for act in play.acts_of(b):
            if act.save and act.id not in b.spent and (not act.uses or b.use_of(act.id)):
                out.append(ActionSpec(kind=f"act:{act.id}", targets=foes))
    if b.sheet.get("classes"):
        for sid in sorted(spells_of(b), key=lambda s: (spell(s).level, s)):
            s = spell(sid)
            room = (
                b.action > b.flags.get("surge_left", 0)
                if s.cost == "action"
                else b.bonus > 0
                if s.cost == "bonus"
                else False
            )
            if s.target.get("on_hit") or not room:
                continue
            if any(o["op"] == "story" for o in s.always) or play.slot_for(b, sid, s.level) is None:
                continue
            who = s.target.get("who", "enemy")
            targets = (
                []
                if s.target.get("self") and not s.target.get("weapon")
                else allies
                if who == "ally"
                else foes
                if who == "enemy"
                else [*foes, *allies]
            )
            if any(o["op"] == "revive" for o in s.always):
                targets = [x.id for x in play.st.bodies.values() if x.dead and x.team == b.team]
                if not targets:
                    continue
            if targets or s.target.get("self"):
                out.append(ActionSpec(kind=f"cast:{sid}", targets=targets))
        for key, who in uses_now(play, b).items():
            targets = (
                foes
                if who == "foe"
                else allies
                if who == "ally"
                else [x for x in (*foes, *allies) if who == "any" or x != b.id]
                if who in ("any", "other")
                else []
            )
            out.append(ActionSpec(kind=f"use:{key}", targets=targets))
        light = b.flags.get("light") and not b.flags.get("extra") and _second(b, b.flags["light"])
        if b.bonus > 0 and light and foes and not b.form:
            out.append(ActionSpec(kind="offhand", targets=foes))
        for name, n in b.sheet.get("pack", {}).items():
            it = item(name)
            if not (n > 0 and it and it.one_use) or b.form:
                continue
            scroll = it.category == "Scroll"
            if (b.action if scroll else b.bonus) > 0:
                if scroll and not (magic and _casts_now(play, b)):
                    continue
                who_ = [*foes, *allies] if scroll else allies
                out.append(ActionSpec(kind=f"item:{name}", targets=who_))
        for name in b.sheet.get("items", []):
            it = item(name)
            if it and it.active and _holds(b, name):
                free = it.active["cost"] == "free"
                room = free or (b.bonus > 0 if it.active["cost"] == "bonus" else magic)
                if room and b.sheet.get("charges", {}).get(name, it.charges or 1) > 0:
                    targets = foes if it.active.get("foe") else []
                    if targets or not it.active.get("foe"):
                        out.append(ActionSpec(kind=f"item:{name}", targets=targets))
            able = magic and _casts_now(play, b)
            if (it and it.spells and able and _holds(b, name)) and b.sheet.get("charges", {}).get(
                name, it.charges
            ) >= min(it.spells.values()):
                out.append(ActionSpec(kind=f"item:{name}", targets=[*foes, *allies]))
    keep = b.conc if b.conc.get("again") else b.flags.get("again") or {}
    if (stray_mark(play, b) and b.bonus > 0 and foes) or (
        keep
        and not _too_soon(b, keep)
        and (magic if (keep.get("again") or keep.get("cost")) == "action" else b.bonus > 0)
        and foes
    ):
        out.append(ActionSpec(kind="again", targets=foes))
    if foes and any(
        z.source == b.id
        and z.spec.get("move")
        and {
            "action": magic,
            "free": z.id not in b.flags.get("moved_zones", []),
        }.get(z.spec.get("move_cost", ""), b.bonus > 0)
        for z in play.st.zones
    ):
        out.append(ActionSpec(kind="move-spell", targets=foes))
    if b.action <= 0 and b.flags.get("haste"):
        out += [ActionSpec(kind=k) for k in ("dash", "disengage", "hide")]
    if b.action > 0:
        if foes:
            out += [
                ActionSpec(kind="grapple", targets=foes),
                ActionSpec(kind="shove", targets=foes),
                ActionSpec(kind="push", targets=foes),
            ]
        out += [ActionSpec(kind=k) for k in ("dash", "disengage", "dodge", "hide")]
        near = [f for f in foes if play.gap(b, play.b(f)) <= play.left(b) + 5]
        down = [x.id for x in play.allies(b) if x.hp <= 0 and not x.stable]
        if (near and len(allies) > 1) or down:
            out.append(ActionSpec(kind="help", targets=[*near, *down]))
        if any(f.flags.get("hidden") for f in play.foes(b)):
            out.append(ActionSpec(kind="search"))
        if any(e.escape for e in b.effects):
            out.append(ActionSpec(kind="escape"))
        out.append(ActionSpec(kind="flee"))
    if b.conc:
        out.append(ActionSpec(kind="end-spell"))
    if held := play.held_by(b):
        out.append(ActionSpec(kind="release", targets=[x.id for x in held]))
    if play.left(b) >= 5:
        out.append(ActionSpec(kind="move"))
    out += [ActionSpec(kind="turn"), ActionSpec(kind="end")]
    return out


def cell(value: Any) -> grid.Cell:
    if (
        isinstance(value, list | tuple)
        and len(value) == 2
        and all(isinstance(v, int) and not isinstance(v, bool) for v in value)
    ):
        return (int(value[0]), int(value[1]))
    raise Refused("a square is two whole numbers: [x, y]")


def _target(
    play: Play, b: Body, target: str | None, *, dead: bool = False, foe: bool = False
) -> Body:
    """Whom a step is for; the nearest foe when it names nobody. Only who is there to be reached,
    and with `foe` only someone it may harm. `dead`: for what brings them back."""
    if target is None:
        foes = _marks(play, b)
        if not foes:
            raise Refused("there is no one to strike")
        return foes[0]
    if target not in play.st.bodies:
        raise Refused(f"no one called {target!r} is in this fight")
    t = play.b(target)
    if t.gone or t.fled or (t.dead and not dead) or (play.away(t) and t.id != b.id):
        raise Refused(f"{target} is beyond that")
    if t.team != b.team and _unseen(play, b, t):
        raise Refused(f"{target} is in hiding: `search` first")
    if foe:
        if t.id == b.id or play.team(t) == play.team(b):
            raise Refused("that is one of your own")
        _charmed(play, b, t)
    return t


def step(play: Play, b: Body, kind: str, target: str | None, data: dict[str, Any]) -> bool:
    """Does one step. True when it ends the turn. Raises `Refused`, having changed nothing that
    matters: a refused turn is thrown away whole."""
    data = options(data)
    if target is not None and not isinstance(target, str):
        raise Refused("`target_id` is one id")
    if kind != "end" and not play.can_act(b):
        raise Refused("you can't act now")
    if data.get("to") is not None and kind != "move" and kind not in MOVERS:
        _walk(play, b, cell(data["to"]))
    if kind == "end":
        return True
    if kind == "move":
        if data.get("to") is not None:
            _walk(play, b, cell(data["to"]))
        elif target:
            play.approach(b, _target(play, b, target), play._melee(b))
        else:
            foes = _marks(play, b)
            if foes:
                play.approach(b, foes[0], play._melee(b))
        return False
    if kind == "end-spell":
        if not b.conc:
            raise Refused("you aren't concentrating on a spell")
        play.break_conc(b)
        return False
    if kind == "release":
        held = [x for x in play.held_by(b) if target in (None, x.id)]
        if not held:
            raise Refused("you have no hold on them")
        for x in held:
            for e in [e for e in x.effects if "grappled" in e.conditions and e.source == b.id]:
                play.drop(x, e, "ends")
        return False
    if kind == "drop-prone":
        play.fell(b, b)
        return False
    if kind == "stand":
        if not play.stand(b):
            raise Refused("you can't stand up now")
        return False
    if kind == "attack":
        _attack(play, b, _target(play, b, target), data)
    elif kind == "offhand":
        _offhand(play, b, target, data)
    elif kind.startswith("act:"):
        act = next((x for x in play.acts_of(b) if x.id == kind[4:]), None)
        if act is None or (b.sheet.get("classes") and not b.form):
            raise Refused(f"there is no {kind[4:]!r} to use")
        if act.id in b.spent:
            raise Refused(f"{act.name} hasn't come back yet")
        if act.uses and not b.use_of(act.id):
            raise Refused(f"{act.name} is used up")
        _action(b)
        t = _target(play, b, target, foe=bool(act.attack or act.save))
        if not act.target.get("area") and not play.approach(b, t, act):
            raise Refused(f"{act.name} can't reach that far")
        if act.recharge:
            b.spent.append(act.id)
        if act.uses:
            b.spend(act.id)
        play.perform(b, act, [t.id], t.pos)
    elif kind.startswith("cast:"):
        _cast(play, b, kind[5:], target, data)
    elif kind.startswith("use:"):
        _use(play, b, kind[4:], target, data)
    elif kind.startswith("item:"):
        _item(play, b, kind[5:], target, data)
    elif kind == "again":
        _again(play, b, _target(play, b, target), data)
    elif kind == "move-spell":
        z = next((z for z in play.st.zones if z.source == b.id and z.spec.get("move")), None)
        if z is None:
            raise Refused("no spell of yours can be moved")
        cost = z.spec.get("move_cost")
        if cost == "free":
            if z.id in b.flags.get("moved_zones", []):
                raise Refused("you have moved it already this turn")
            b.flags["moved_zones"] = [*b.flags.get("moved_zones", []), z.id]
        else:
            _action(b, magic=True) if cost == "action" else _bonus(b)
        to = cell(data["at"]) if data.get("at") is not None else _target(play, b, target).pos
        if grid.gap(z.at, 1, to, 1) > z.spec["move"]:
            n = z.spec["move"] // 5
            dx, dy = to[0] - z.at[0], to[1] - z.at[1]
            to = (z.at[0] + max(-n, min(n, dx)), z.at[1] + max(-n, min(n, dy)))
        play.move_zone(z, to)
    elif kind in ("grapple", "shove", "push"):
        t = _target(play, b, target)
        if t.id == b.id:
            raise Refused("that is you")
        _charmed(play, b, t)
        unarmed = (
            weapon_act(b, "unarmed") if b.sheet.get("classes") and not b.form else play._melee(b)
        )
        _swing(play, b)
        if unarmed is None or not play.approach(b, t, unarmed):
            raise Refused("they are out of reach")
        play.grapple(b, t, kind)
    elif kind in ("dash", "disengage", "dodge", "hide", "search"):
        if b.action > 0 or kind not in ("dash", "disengage", "hide") or not b.flags.get("haste"):
            _action(b)
        else:
            _only_thing(b, b.moved)
            b.flags.pop("haste")
        play.basic(b, kind)
        if kind == "disengage" and data.get("to") is None and not data.get("stay"):
            near = [f for f in play.foes(b) if play.gap(b, f) <= 10]
            if near and data.get("away", True):
                play.run_from(b, near[0], play.left(b))
    elif kind == "help":
        t = _target(play, b, target)
        if t.id == b.id:
            raise Refused("help someone else")
        if not play.approach(b, t, weapon_act(b, "unarmed") if b.sheet.get("classes") else None):
            if play.gap(b, t) > 5:
                raise Refused("they are out of reach")
        if t.team == b.team and t.hp > 0:
            raise Refused("help by distracting a foe within 5 feet, or by tending the fallen")
        _action(b)
        if t.team == b.team:
            if play.check(b, "medicine", 10):
                t.stable, t.deaths = True, [0, 0]
                play.say(f"{b.id} steadies {t.id}")
        else:  # the next of your allies to attack it has Advantage
            play.lend(
                b,
                t,
                "Distracted",
                [{"k": "adv_vs", "once": True, "not_by": b.id}],
                {"kind": "start", "whose": "source"},
            )
            play.say(f"{b.id} distracts {t.id}")
    elif kind == "escape":
        _action(b)
        play.escape(b)
    elif kind == "flee":
        _action(b)
        _flee(play, b)
    else:
        raise Refused(f"{kind!r} isn't something to do in a fight")
    if data.get("to") is not None and kind in MOVERS:
        _walk(play, b, cell(data["to"]))
    return False


def _walk(play: Play, b: Body, to: grid.Cell) -> None:
    if b.pos == to:
        return
    if not play.speed(b):
        raise Refused("your Speed is 0: you can't move")
    if play.is_(b, "prone"):
        play.stand(b)
    if not play.walk(b, to, play.left(b)) and b.up and play.speed(b):
        raise Refused(f"you can't get to {list(to)} with the {play.left(b)} feet you have left")


def _only_thing(b: Body, moved: float = 0) -> None:
    """Dazed, it moves or takes an action or a Bonus Action: one of the three."""
    if any(m["k"] == "one_thing" for e in b.effects for m in e.mods):
        if moved or b.flags.get("did"):
            raise Refused("dazed, you can move, act or take a Bonus Action: one of them")
        b.flags["did"] = b.flags["acted"] = True


def _action(b: Body, magic: bool = False) -> None:
    if magic and b.action <= b.flags.get("surge_left", 0):
        raise Refused("the action from an Action Surge can't be a Magic action")
    if any(m["k"] == "one_act" for e in b.effects for m in e.mods) and b.bonus <= 0:
        raise Refused("you can take an action or a Bonus Action this turn, not both")
    if b.action <= 0:
        raise Refused("you have no action left this turn")
    _only_thing(b, b.moved)
    b.action -= 1
    # the action an Action Surge gives is never a Magic action, so others use it up first
    if not magic and b.flags.get("surge_left"):
        b.flags["surge_left"] = 0


def _bonus(b: Body) -> None:
    if any(m["k"] == "one_act" for e in b.effects for m in e.mods) and b.action <= 0:
        raise Refused("you can take an action or a Bonus Action this turn, not both")
    if b.bonus <= 0:
        raise Refused("you have no Bonus Action left this turn")
    _only_thing(b, b.moved)
    b.bonus -= 1


def _swing(play: Play, b: Body) -> None:
    """One attack out of an Attack action, starting one when none is under way."""
    if not b.flags.get("attacks_left"):
        if b.action > 0:
            _action(b)
            b.flags["attacks_left"] = attack_count(b)
            b.flags.pop("loaded", None)
        elif b.flags.get("haste"):
            _only_thing(b, b.moved)
            b.flags.pop("haste")
            b.flags["attacks_left"] = 1
            b.flags.pop("loaded", None)
        else:
            raise Refused("you have no action left this turn")
    b.flags["attacks_left"] -= 1
    b.flags["attacked"] = True


def _attack(play: Play, b: Body, t: Body, data: dict[str, Any]) -> None:
    """The Attack action: every attack it has, unless `once` asks for a single one."""
    if t.id == b.id or (t.team == b.team and not data.get("friend")):
        raise Refused("that is one of your own (send `friend` to mean it)")
    _charmed(play, b, t)
    if data.get("smite"):
        _may_smite(play, b, data)
    if data.get("brutal"):
        _may_brutal(b, data)
    if b.form or b.own_acts or not b.sheet.get("classes"):
        _creature_attack(play, b, t, data)
        return
    weapon = str(data.get("weapon") or "")
    if weapon and weapon != "unarmed" and weapon not in b.sheet["weapons"]:
        raise Refused(f"you aren't carrying a {weapon.replace('-', ' ')}")
    if not weapon:
        carried = [b.sheet.get("wielded") or "unarmed", *b.sheet["weapons"], "unarmed"]
        acts = [weapon_act(b, w) for w in dict.fromkeys(carried)]
        weapon = next(
            (
                x.id
                for x in acts
                if play.reaches(b, t, x)
                or play.gap(b, t) <= play.left(b) + (x.attack or {}).get("reach", 5)
            ),
            acts[0].id,
        )
    if weapon != "unarmed" and weapon != b.sheet.get("wielded"):
        b.sheet["wielded"] = weapon
        b.ac = armor_class(b.sheet, b.abilities)  # a two-handed weapon leaves no arm for a shield
    act = weapon_act(b, weapon)
    props = (act.attack or {}).get("props", "")
    if data.get("smite") and (act.attack or {}).get("kind") == "ranged":
        if data["smite"] != "ensnaring-strike":
            raise Refused("a smite goes with a melee weapon or a fist")
    if play.held_by(b) and ("Two-Handed" in props or (weapon != "unarmed" and b.sheet["shield"])):
        raise Refused("you need that hand to hold on: release them first")
    if not play.reaches(b, t, act) and not play.approach(b, t, act):
        if not b.up:
            return
        if b.action > 0 and not b.flags.get("attacks_left"):
            # nothing in reach, and nothing struck yet: the action goes on getting there
            _action(b)
            play.basic(b, "dash")
            play.approach(b, t, act)
            play.say(f"{t.id} is too far to strike this turn")
            return
        raise Refused(f"{t.id} is out of reach")
    if (
        (act.attack or {}).get("kind") == "both"
        and play.gap(b, t) > 5
        and play.left(b) >= 5
        and data.get("to") is None
        and not play.one_thing(b)
    ):
        play.approach(b, t, weapon_act(b, "unarmed"))
    if data.get("breath"):
        if not b.use_of("breath-weapon"):
            raise Refused("you have no breath left")
        _swing(play, b)  # it takes the place of one attack
        _breath(play, b, t, data)
        if not b.flags.get("attacks_left") or data.get("once") or not b.up or play.over():
            return
    if data.get("reckless") and "reckless-attack" in b.traits:
        b.flags["reckless"] = True
        play.lend(b, b, "Reckless", [{"k": "adv_vs"}], {"kind": "start", "whose": "target"})
    first = True
    while first or (b.flags.get("attacks_left") and not data.get("once")):
        first = False
        if not t.up:
            near = [f for f in _marks(play, b) if play.reaches(b, f, act)]
            if not near:
                near = [f for f in _marks(play, b) if play.approach(b, f, act)][:1]
            if not near or not b.up:
                break
            t = near[0]
        if "Loading" in props and b.flags.get("loaded"):
            if b.flags.get("shot"):
                break
            if b.flags.get("attacks_left"):  # another action may begin; this one has had its shot
                if b.action <= 0 and not b.flags.get("haste"):
                    raise Refused(f"the {act.name} takes time to load: one shot for each action")
                b.flags["attacks_left"] = 0
        _swing(play, b)
        b.flags["shot"] = b.flags["loaded"] = "Loading" in props
        if act.attack and act.attack["weapon"] != "unarmed" and "Light" in act.attack["props"]:
            b.flags["light"] = weapon
        play.attack(b, t, act, opts=data)
        if not b.up or play.over():
            break
    b.flags.pop("shot", None)
    # Nick: the Light weapons' extra attack comes with the Attack action, for no Bonus Action
    second = _second(b, weapon) if b.flags.get("light") and not b.flags.get("extra") else ""
    if second and b.up and t.up and not data.get("once") and not play.held_by(b):
        other = weapon_act(b, second, offhand=True)
        nick = "nick" in ((act.attack or {})["mastery"], (other.attack or {})["mastery"])
        if nick and play.reaches(b, t, other):
            b.flags["extra"] = True
            play.attack(b, t, other, opts=data)


def _may_smite(play: Play, b: Body, data: dict[str, Any]) -> None:
    """A smite asked for is refused before the dice fall, not forgotten after them."""
    known = [s for s in SMITES if s in ch.castable(b.sheet)] if b.sheet.get("classes") else []
    asked = data["smite"]
    if not known or (isinstance(asked, str) and asked not in known):
        raise Refused(f"you can't cast {asked if isinstance(asked, str) else 'a smite'}")
    sid = asked if isinstance(asked, str) else known[0]
    if b.bonus <= 0:
        raise Refused("a smite takes your Bonus Action, and it's spent")
    if play.slot_for(b, sid, data.get("smite_level", 0)) is None:
        raise Refused(_no_slot(play, b, spell(sid).name))


def _may_brutal(b: Body, data: dict[str, Any]) -> None:
    """A Brutal Strike's effects: one of them, or two different ones from level 17."""
    level = ch.levels(b.sheet).get("barbarian", 0)
    some = data["brutal"] if isinstance(data["brutal"], list) else [data["brutal"]]
    some = ["forceful" if x is True else x for x in some if x]
    if late := [x for x in some if level < BRUTAL[x]]:
        raise Refused(f"{late[0]} comes at barbarian level {BRUTAL[late[0]]}")
    if len(set(some)) != len(some) or (len(some) > 1 and level < 17):
        raise Refused("two different Brutal Strike effects come at barbarian level 17")
    data["brutal"] = some


def _no_slot(play: Play, b: Body, name: str) -> str:
    if b.form:
        return "you can't cast spells in this shape"
    if b.flags.get("leveled"):
        return "one spell slot a turn"
    return f"you have no spell slot for {name}, or can't cast here"


def _second(b: Body, first: str) -> str:
    """Another Light weapon than the one just used: a second dagger counts, the same one doesn't."""
    light = [w for w in b.sheet["weapons"] if "Light" in table("weapons")[w]["properties"]]
    if first in light:
        light.remove(first)
    return next(iter(light), "")


def _reachable(play: Play, b: Body, target: str | None, act: Act) -> Body:
    """Whom another blow falls on: who was named, or someone else in reach once they have fallen."""
    if target in play.st.bodies and not play.b(target).up:
        near = [f for f in _marks(play, b) if play.reaches(b, f, act)]
        if near:
            return near[0]
    return _target(play, b, target, foe=True)


def _offhand(play: Play, b: Body, target: str | None, data: dict[str, Any]) -> None:
    first = b.flags.get("light")
    if not first:
        raise Refused("the second attack comes after attacking with a Light weapon")
    if b.flags.get("extra"):
        raise Refused("you have made that extra attack already this turn")
    if play.held_by(b):
        raise Refused("you need that hand to hold on: release them first")
    second = _second(b, str(first))
    if want := data.get("weapon"):
        light = [w for w in b.sheet["weapons"] if "Light" in table("weapons")[w]["properties"]]
        second = want if want in light and (want != first or light.count(want) > 1) else ""
    if not second:
        raise Refused("that needs a second Light weapon")
    act = weapon_act(b, second, offhand=True)
    t = _reachable(play, b, target, act)
    if not play.approach(b, t, act):
        raise Refused("they are out of reach")
    _bonus(b)
    b.flags["extra"] = True
    play.attack(b, t, act, opts=data)


def _creature_attack(play: Play, b: Body, t: Body, data: dict[str, Any]) -> None:
    from uro_5e.planner import _multi, ways

    acts = [x for x in play.acts_of(b) if x.attack]
    if not acts:
        raise Refused("this shape has no attack")
    among = ways(b) or [[{"atk": [x.name for x in acts]}]]
    if b.action <= 0 and b.flags.get("haste"):  # Haste's action is one attack
        _only_thing(b, b.moved)
        b.flags.pop("haste")
        among = [[{"atk": [x.name for x in acts]}]]
    else:
        _action(b)
    way = among[0]
    if data.get("weapon"):
        named = [x.name for x in acts if x.id == data["weapon"]]
        if not named:
            raise Refused(f"this shape has no {data['weapon']!r}")
        # the way that has it, with nothing else put in its place
        way = [{"atk": named}]
        for w in among:
            if any(named[0] in st.get("atk", []) for st in w):
                way = w
                break
    if (
        not _multi(
            play,
            b,
            way,
            [t, *[f for f in _marks(play, b) if f.id != t.id]],
        )
        and b.up
    ):
        play.basic(b, "dash")
        play.approach(b, t, acts[0])


def _cast(play: Play, b: Body, sid: str, target: str | None, data: dict[str, Any]) -> None:
    if sid not in spells_of(b):
        raise Refused(f"you can't cast {sid.replace('-', ' ')}")
    s = spell(sid)
    if s.target.get("on_hit"):
        raise Refused(f"{s.name} is cast as you hit: send `smite` with the attack")
    if s.cost == "long":
        raise Refused(f"{s.name} takes too long to cast in a fight")
    level = play.slot_for(b, sid, data.get("level") or s.level)
    if level is None:
        raise Refused(_no_slot(play, b, s.name))
    meta = _meta(b, data)
    if "twinned" in meta and not s.scale.get("count"):
        raise Refused(f"{s.name} can't be Twinned: a higher slot gives it no second target")
    ids, at = _aim(play, b, s, level, target, data)
    quick = "quickened" in meta and s.cost == "action"
    if quick and b.flags.get("leveled"):
        raise Refused("a spell can't be Quickened after one of level 1 or higher this turn")
    if s.cost == "bonus" or quick:
        _bonus(b)
    else:
        _action(b, magic=True)
    _pay_meta(play, b, meta)
    play.pay(b, sid, level)
    if quick:
        b.flags["leveled"] = True
    if data.get("overchannel") and "overchannel" in b.traits and 1 <= level <= 5:
        b.flags["overchannel"] = True
        before = b.use_of("overchannelled")
        b.sheet["uses"]["overchannelled"] = before + 1
        if before:  # the first is free; each after costs more, and nothing wards it off
            hurt = play.roll(f"{(1 + before) * level}d12")
            b.hp = max(0, b.hp - hurt)
            play.say(f"{b.id} is torn by the power: {hurt}")
            if b.hp <= 0:
                play._drop_to_zero(b, None, 0, {"necrotic"}, False, hurt, False)
                return
    play.cast(b, sid, ids, level=level, at=at, opts={**data, "metamagic": meta})


def _aim(
    play: Play, b: Body, s: Act, level: int, target: str | None, data: dict[str, Any]
) -> tuple[list[str], grid.Cell | None]:
    """Whom a spell is cast on, or where, once the caster has come close enough."""
    sid = s.id
    at = cell(data["at"]) if data.get("at") is not None else None
    if s.target.get("weapon"):
        t = _target(play, b, target, foe=True)
        if not play.approach(b, t, weapon_act(b, b.sheet.get("wielded") or "unarmed")):
            raise Refused("they are out of reach")
        return [t.id], None
    if s.target.get("self") and not s.target.get("area"):
        return [b.id], at
    ids = list(data.get("targets") or ([target] if target else []))
    back = any(o["op"] == "revive" for o in s.always)
    sight = "you can see" in s.text and not s.attack and not s.target.get("area")
    for x in ids:
        t = _target(play, b, x, dead=back)
        if sight and t.id != b.id and not play.sees(b, t):
            raise Refused(f"you can't see {x}")
        if s.target.get("who", "enemy") == "enemy":
            _charmed(play, b, t)
    if at is not None and s.target.get("area"):
        ids = []  # the spot says it all
    most = s.target.get("count")
    if most is not None:
        most += s.scale.get("count", 0) * max(0, level - s.level)
        if "twinned" in _meta(b, data) and s.scale.get("count"):
            most += 1
    if s.attack or sid == "magic-missile":
        most = None  # a ray or a dart may strike the same one again
    else:
        ids = list(dict.fromkeys(ids))
    if not ids and not s.target.get("self") and not (at is not None and s.target.get("area")):
        if s.target.get("who") == "ally":
            ids = [x.id for x in [b, *[a for a in play.allies(b) if a.id != b.id]]]
        else:
            ids = [f.id for f in _marks(play, b)]
        ids = ids[: most or 1]
        if not ids:
            raise Refused("there is no one to cast it on")
    if most is not None and len(ids) > most:
        raise Refused(f"{s.name} reaches at most {most}")
    reach = s.target.get("range", 0) + play.farther(b, s)
    if "distant" in _meta(b, data):
        reach = 30 if reach <= 5 and not s.attack else reach * 2
    if (s.attack and s.attack["kind"] == "melee" and s.target.get("range", 5) <= 5) or (
        reach == 5 and ids and ids[0] != b.id
    ):
        if not play.approach(
            b, play.b(ids[0]), s.model_copy(update={"attack": None, "target": {"range": 5}})
        ):
            raise Refused("they are out of reach")
    elif not s.target.get("self") and s.target.get("origin") != "self":
        for x in ids:
            t = play.b(x)
            if play.gap(b, t) > reach:
                if not play.approach(b, t, s.model_copy(update={"attack": None})):
                    raise Refused(
                        f"{s.name} reaches {reach} feet, and they are {play.gap(b, t)} away"
                    )
            if play.cover(b, t) == 99 and x != b.id:
                if not play.approach(b, t, s.model_copy(update={"attack": None})):
                    raise Refused("a wall is in the way")
        if at is not None and not grid.inside(at):
            raise Refused("that spot is off the ground you fight on")
        if at is not None and grid.gap(b.pos, grid.SIZE[b.size], at, 1) > max(reach, 5):
            raise Refused(f"{s.name} reaches {reach} feet")
        if at is not None and s.target.get("area"):
            at = _open(play, b, at, s.name)
    elif s.target.get("origin") == "self" and ids and at is None:
        t = play.b(ids[0])
        size = s.target.get("area", {}).get("size", 5)
        if play.gap(b, t) > size:
            play.approach(b, t, s.model_copy(update={"attack": None, "target": {"range": size}}))
    return ids, at


def _open(play: Play, b: Body, at: grid.Cell, name: str) -> grid.Cell:
    """Where a spell sent to a spot comes to: there, or this side of the wall in between."""
    walls = play.walls()
    ways = [[*grid.line(c, at), at] for c in grid.cells_of(b.pos, grid.SIZE[b.size])]
    if not walls or any(not walls & set(way) for way in ways):
        return at
    stops = []
    for way in ways:
        clear = b.pos
        for c in way:
            if c in walls:
                break
            clear = c
        stops.append(clear)
    to = grid.nearest(stops, at) or b.pos
    play.say(f"{name} stops at the wall, at {list(to)}")
    return to


META_COST = {
    "careful": 1,
    "distant": 1,
    "empowered": 1,
    "extended": 1,
    "heightened": 2,
    "quickened": 2,
    "seeking": 1,
    "subtle": 1,
    "transmuted": 1,
    "twinned": 1,
}


def _meta(b: Body, data: dict[str, Any]) -> list[str]:
    asked: list[str] = list(dict.fromkeys(data.get("metamagic") or []))
    known = b.sheet.get("metamagic", [])
    wrong = [x for x in asked if x not in known]
    if wrong:
        raise Refused(f"you don't know the {wrong[0]} Metamagic")
    return asked


def _pay_meta(play: Play, b: Body, meta: list[str]) -> None:
    free = [m for m in meta if m in ("empowered", "seeking")]  # these join any other
    flowing = ch.levels(b.sheet).get("sorcerer", 0) >= 7 and play.eff(b, "Innate Sorcery")
    if len(meta) - len(free) > (2 if flowing else 1):
        raise Refused("that is too many Metamagic options for one spell")
    cost = sum(META_COST[m] for m in meta)
    if cost > b.use_of("sorcery-points"):
        raise Refused(f"that takes {cost} Sorcery Points")
    if cost:
        b.spend("sorcery-points", cost)


MARKS = ("hex", "hunters-mark")


def stray_mark(play: Play, b: Body) -> bool:
    """Whether its Hex or Hunter's Mark has outlived whom it was on."""
    return b.conc.get("spell") in MARKS and not any(
        x.up and any(e.conc == b.id for e in x.effects) for x in play.st.bodies.values()
    )


def _too_soon(b: Body, keep: dict[str, Any]) -> bool:
    """A blow for a Bonus Action comes on later turns than the casting's own."""
    cost = keep.get("again") or keep.get("cost")
    return bool(cost == "bonus" and keep.get("turn") == b.flags.get("turns", 0))


def _again(play: Play, b: Body, t: Body, data: dict[str, Any]) -> None:
    """A spell that goes on: another blow of a Spiritual Weapon, another bolt called down."""
    if b.conc.get("spell") in MARKS:
        s = spell(b.conc["spell"])
        if not stray_mark(play, b):
            raise Refused(f"{s.name} moves once whom it marks has fallen")
        _charmed(play, b, t)
        if play.gap(b, t) > s.target["range"] or not play.sees(b, t):
            raise Refused("you can't see them, or they are too far")
        _bonus(b)
        play.choice = data.get("choice", "")
        play.say(f"{b.id} moves {s.name} to {t.id}")
        play.apply(s.always, b, t, s, level=b.conc["level"])
        return
    keep = b.conc if b.conc.get("again") else b.flags.get("again")
    if not keep:
        raise Refused("no spell of yours goes on from here")
    s = spell(keep["spell"])
    _charmed(play, b, t)
    if _too_soon(b, keep):
        raise Refused(f"{s.name} strikes again on your later turns")
    cost = keep.get("again") or keep.get("cost")
    if s.target.get("same") and t.id not in keep.get("on", []):
        raise Refused(f"{s.name} stays on whom it was cast on")
    if feet := s.target.get("step"):
        if grid.gap(tuple(keep["at"]), 1, t.pos, grid.SIZE[t.size]) > feet + 5:
            raise Refused(f"it moves {feet} feet, and they are farther from it than that")
        keep["at"] = t.pos
    elif not s.target.get("area") and not (s.attack and s.attack["kind"] == "melee"):
        if play.gap(b, t) > max(5, s.target.get("range", 5)) or play.cover(b, t) == 99:
            raise Refused(f"{s.name} doesn't reach them")
    elif s.target.get("area") and s.target.get("origin") != "self" and data.get("at") is not None:
        if grid.gap(b.pos, 1, cell(data["at"]), 1) > s.target.get("range", 5):
            raise Refused(f"{s.name} doesn't reach that far")
    _action(b, magic=True) if cost == "action" else _bonus(b)
    play.say(f"{b.id}: {s.name} again")
    at = cell(data["at"]) if data.get("at") is not None else t.pos
    if s.target.get("area"):
        if s.target.get("origin") != "self":
            at = _open(play, b, at, s.name)
        play.shared = {}
        for x in play.in_area(b, s, at, {}, keep["level"]):
            ok = play.save(x, (s.save or {})["ability"], play._dc(b, s, 0), "magic")
            play._saved(b, x, s, ok, keep["level"], 0)
        play.shared = None
        return
    if (
        s.attack
        and s.attack["kind"] == "melee"
        and s.attack["reach"] <= 5
        and not play.approach(b, t, s)
    ):
        raise Refused("they are out of reach")
    b.flags["casting_level"] = keep["level"]
    play._resolve(b, s, [t], keep["level"], data)


def _breath(play: Play, b: Body, t: Body, data: dict[str, Any]) -> None:
    b.spend("breath-weapon")
    kind = ch.DRAGON[b.sheet["lineage"]]
    n = 1 + (b.level >= 5) + (b.level >= 11) + (b.level >= 17)
    dc = 8 + b.mod("con") + b.pb
    area = {"shape": "cone", "size": 15}
    if data.get("shape") == "line":
        area = {"shape": "line", "size": 30, "width": 5}
    play.say(f"{b.id} breathes {kind}")
    total = play.roll(f"{n}d10")
    for f in play.caught(b, area, t.pos, True):
        ok = play.save(f, "dex", dc - play.cover(b, f) % 99)
        play.hurt(f, [(total // (2 if ok else 1), kind)], b)


def _rounds(n: int) -> dict[str, Any]:
    return {"kind": "rounds", "rounds": n}


def _use(play: Play, b: Body, key: str, target: str | None, data: dict[str, Any]) -> None:
    now = uses_now(play, b)
    if key not in now:
        raise Refused(f"you can't use {key.replace('-', ' ')} now")
    own = ch.levels(b.sheet)
    who = _target(play, b, target, dead=key == "divine-intervention") if target else b
    if key in BONUS_USES or key == "quick-dash":
        _bonus(b)
    elif key in ACTION_USES or key == "dragons-breath":
        _action(b, magic=key in MAGIC_USES)
    if key == "rage":
        b.spend("rage")
        b.flags["rage_fed"] = True
        play.lend(b, b, "Rage", [{"k": "no_spells"}], _rounds(100))
        if own["barbarian"] >= 7:  # Instinctive Pounce
            b.dash += play.speed(b) // 2
        if b.conc:
            play.break_conc(b)
        play.say(f"{b.id} rages")
        for e in [e for e in b.effects if set(e.conditions) & {"charmed", "frightened"}]:
            if "mindless-rage" in b.traits:
                play.drop(b, e, "ends")
    elif key == "rage-on":
        b.flags["rage_fed"] = True
    elif key == "superior-defense":
        b.spend("focus", 3)
        kinds = ("acid", "bludgeoning", "cold", "fire", "lightning", "necrotic", "piercing",
                 "poison", "psychic", "radiant", "slashing", "thunder")  # fmt: skip
        mods = [{"k": "resist", "type": t} for t in kinds]
        play.lend(b, b, "Superior Defense", mods, _rounds(10))
    elif key == "spell-to-points":
        have = [int(k) for k, n in b.sheet["slots"].items() if n > 0]
        level = data.get("level") or min(have)
        if level not in have:
            raise Refused(f"you have no level {level} slot")
        most = ch.class_row("sorcerer", own["sorcerer"])["points"]
        if b.use_of("sorcery-points") >= most:
            raise Refused("your sorcery points are full")
        play.say(f"{b.id} turns a level {level} slot into sorcery points")
        b.sheet["slots"][str(level)] -= 1
        b.sheet["uses"]["sorcery-points"] = min(most, b.use_of("sorcery-points") + level)
    elif key in ("font-of-inspiration", "wild-resurgence"):
        have = [int(k) for k, n in b.sheet["slots"].items() if n > 0]
        level = data.get("level") or min(have)
        if level not in have:
            raise Refused(f"you have no level {level} slot")
        b.sheet["slots"][str(level)] -= 1
        back = "wild-shape" if key == "wild-resurgence" else "bardic-inspiration"
        b.sheet["uses"][back] = b.use_of(back) + 1
        if key == "wild-resurgence":
            b.flags["resurged"] = True  # once a turn
    elif key == "font-of-magic":
        level = data.get("level") or 1
        cost = {1: (2, 2), 2: (3, 3), 3: (5, 5), 4: (6, 7), 5: (7, 9)}.get(level, (99, 99))
        if b.use_of("sorcery-points") < cost[0] or own["sorcerer"] < cost[1]:
            raise Refused(f"you can't make a level {level} slot now")
        b.spend("sorcery-points", cost[0])
        play.say(f"{b.id} makes a level {level} slot of {cost[0]} sorcery points")
        b.sheet["slots"][str(level)] = b.sheet["slots"].get(str(level), 0) + 1
    elif key == "divine-intervention":
        _intervene(play, b, target, data)
    elif key == "second-wind":
        b.spend("second-wind")
        play.mend(b, play.rng.die(10) + own["fighter"])
        if "tactical-shift" in b.traits:
            b.dash += play.speed(b) // 2
    elif key == "lay-on-hands":
        if who.id != b.id and not play.approach(b, who, weapon_act(b, "unarmed")):
            raise Refused("they are out of reach")
        pool = b.use_of("lay-on-hands")
        if data.get("cure") and pool < 5:
            raise Refused("that takes 5 points, and you have fewer")
        n = min(
            pool - (5 if data.get("cure") else 0),
            data.get("amount") or who.max_hp,
            who.max_hp - who.hp,
        )
        if n <= 0 and not data.get("cure"):
            raise Refused("they aren't hurt")
        b.spend("lay-on-hands", n)
        play.mend(who, n)
        if data.get("cure"):  # 5 points for each condition
            names = ["poisoned"]
            if own["paladin"] >= 14:
                names += ["blinded", "charmed", "deafened", "frightened", "paralyzed", "stunned"]
            for name in names:
                if play.is_(who, name) and b.use_of("lay-on-hands") >= 5:
                    b.spend("lay-on-hands", 5)
                    for e in [e for e in who.effects if name in e.conditions]:
                        play.drop(who, e, "ends")
    elif key == "bardic-inspiration":
        if who.id == b.id:
            raise Refused("inspire someone else")
        if play.gap(b, who) > 60:
            raise Refused("that reaches 60 feet")
        b.spend("bardic-inspiration")
        who.flags["inspired"] = ch.class_row("bard", own["bard"])["die"]
        play.say(f"{b.id} inspires {who.id}")
    elif key == "innate-sorcery":
        b.spend("innate-sorcery") if b.use_of("innate-sorcery") else b.spend("sorcery-points", 2)
        play.lend(b, b, "Innate Sorcery", [], _rounds(10))
    elif key == "wild-shape":
        n = own["druid"]
        most = 1.0 if n >= 8 else 0.5 if n >= 4 else 0.25
        beasts = [
            r
            for r in table("monsters").values()
            if r["type"] == "Beast"
            and cr_value(r["cr"]) <= most
            and (n >= 8 or "Fly" not in r["speed"])
        ]
        want = data.get("form")
        pick = next((r for r in beasts if r["id"] == want), None)
        if want and pick is None:
            raise Refused(f"{want!r} isn't a shape you can take")
        pick = pick or max(beasts, key=lambda r: (cr_value(r["cr"]), r["hp"], r["id"]))
        b.spend("wild-shape")
        play.become(b, pick["id"], temp=n, keep_mind=True)
        b.form["until_temp"] = False
    elif key == "return-to-form":
        temp = b.temp
        play.revert(b)
        b.temp = temp
    elif key == "steady-aim":
        play.lend(
            b,
            b,
            "Steady Aim",
            [{"k": "adv", "on": "attack", "once": True}, {"k": "speed_mult", "v": 0}],
            {"kind": "turn"},
        )
    elif key in ("cunning-dash", "quick-dash", "adrenaline-rush"):
        play.basic(b, "dash")
        if key == "adrenaline-rush":
            b.spend(key)
            play.give_temp(b, b.pb)
    elif key in ("cunning-disengage", "cunning-hide"):
        play.basic(b, key.split("-")[1])
    elif key in ("patient-defense", "step-of-the-wind"):
        paid = b.use_of("focus") > 0 and data.get("focus", True)
        if paid:
            b.spend("focus")
        if key == "patient-defense" or paid:
            play.basic(b, "disengage")
        if key == "step-of-the-wind":
            play.basic(b, "dash")
        elif paid:
            play.basic(b, "dodge")
            if own["monk"] >= 10:
                play.give_temp(b, play.roll(f"2{ch.class_row('monk', own['monk'])['die'][1:]}"))
    elif key in ("flurry", "martial-arts"):
        fist = weapon_act(b, "unarmed")
        t = _reachable(play, b, target, fist)
        if not play.approach(b, t, fist):
            raise Refused("they are out of reach")
        n = 1
        if key == "flurry":
            b.spend("focus")
            n = 3 if own["monk"] >= 10 else 2
        for _ in range(n):
            if not t.up:
                near = [f for f in _marks(play, b) if play.reaches(b, f, fist)]
                if not near:
                    break
                t = near[0]
            play.attack(b, t, fist, opts={**data, "flurry": key == "flurry"})
    elif key == "wholeness-of-body":
        b.spend(key)
        play.mend(b, max(1, play.roll(ch.class_row("monk", own["monk"])["die"]) + b.mod("wis")))
    elif key == "natures-veil":
        b.spend(key)
        play.afflict(b, "invisible", b, {"kind": "end", "whose": "target"}, name="Nature's Veil")
    elif key == "clouds-jaunt":
        b.spend("giant:cloud")
        play.teleport(b, 30, cell(data["at"]) if data.get("at") is not None else None)
    elif key == "large-form":
        b.spend(key)
        play.lend(
            b,
            b,
            "Large Form",
            [{"k": "adv", "on": "check:str"}, {"k": "speed", "v": 10}],
            _rounds(100),
        )
    elif key in ("draconic-flight", "dragon-wings"):
        b.spend(key)
        play.lend(
            b,
            b,
            "Wings",
            [{"k": "fly", "v": 60 if key == "dragon-wings" else play.speed(b)}],
            _rounds(100),
        )
    elif key == "intimidating-presence":
        b.spend(key if b.use_of(key) else "rage")
        dc = 8 + b.mod("str") + b.pb
        for f in play.foes(b):
            if play.gap(b, f) <= 30 and not play.save(f, "wis", dc, "frightened"):
                play.afflict(
                    f,
                    "frightened",
                    b,
                    _rounds(10),
                    save=("wis", dc),
                    when="each",
                    name="Intimidating Presence",
                )
    elif key == "action-surge":
        b.spend(key)
        b.action += 1
        b.flags["surged"], b.flags["surge_left"] = True, 1
        play.say(f"{b.id} surges")
    elif key == "divine-spark":
        b.spend("channel-divinity-cleric")
        n = 1 + (own["cleric"] >= 7) + (own["cleric"] >= 13) + (own["cleric"] >= 18)
        if who.id == b.id:
            raise Refused("that is for another creature")
        if who.team != b.team:
            _charmed(play, b, who)
        top = who.team == b.team and "supreme-healing" in b.traits
        total = play.roll(f"{n}d8", top=top) + b.mod("wis")
        if play.gap(b, who) > 30:
            raise Refused("that reaches 30 feet")
        if who.team == b.team:
            play.mend(who, total)
        else:
            ok = play.save(who, "con", 8 + b.pb + b.mod("wis"), "magic")
            play.hurt(who, [(total // (2 if ok else 1), "radiant")], b, magic=True)
    elif key == "turn-undead":
        b.spend("channel-divinity-cleric")
        dc = 8 + b.pb + b.mod("wis")
        play.say(f"{b.id} turns undead")
        for f in play.foes(b):
            if (
                f.kind == "undead"
                and play.gap(b, f) <= 30
                and not play.save(f, "wis", dc, "magic", "frightened")
            ):
                if own["cleric"] >= 5:
                    play.hurt(
                        f, [(play.roll(f"{max(1, b.mod('wis'))}d8"), "radiant")], b, magic=True
                    )
                got = play.afflict(
                    f, "incapacitated", b, _rounds(10), name="Turned", flees=True, on_damage="ends"
                )
                if got and not play.immune_to(f, "frightened"):
                    got.conditions.append("frightened")
    elif key == "preserve-life":
        b.spend("channel-divinity-cleric")
        pool = 5 * own["cleric"]
        for x in sorted(play.allies(b), key=lambda x: x.hp / x.max_hp):
            if play.gap(b, x) <= 30 and x.hp * 2 <= x.max_hp and pool > 0:
                pool -= play.mend(x, min(pool, x.max_hp // 2 - x.hp))
    elif key == "sacred-weapon":
        b.spend("channel-divinity-paladin")
        play.lend(
            b,
            b,
            "Sacred Weapon",
            [{"k": "attack", "v": max(1, b.mod("cha")), "when": "weapon"}],
            _rounds(100),
        )
    elif key == "abjure-foes":
        b.spend("channel-divinity-paladin")
        dc = 8 + b.pb + b.mod("cha")
        near = sorted((f for f in play.foes(b) if play.gap(b, f) <= 60),
                      key=lambda f: (play.gap(b, f), f.id))  # fmt: skip
        for f in near[: max(1, b.mod("cha"))]:
            if not play.save(f, "wis", dc, "frightened"):
                mods = [{"k": "one_thing"}]
                play.afflict(
                    f, "frightened", b, _rounds(10), name="Abjured", on_damage="ends", mods=mods
                )
    elif key == "lands-aid":
        b.spend("wild-shape")
        t = _target(play, b, target, foe=True)
        if play.gap(b, t) > 60:
            raise Refused("that reaches 60 feet")
        n = 2 + (own["druid"] >= 10) + (own["druid"] >= 14)
        dc = 8 + b.pb + b.mod("wis")
        total = play.roll(f"{n}d6")
        for f in play.foes(b):
            if play.gap(t, f) <= 10:
                ok = play.save(f, "con", dc, "magic")
                play.hurt(f, [(total // (2 if ok else 1), "necrotic")], b, magic=True)
        near = [x for x in play.allies(b) if play.gap(t, x) <= 10]
        if near:
            hurt = min(near, key=lambda x: x.hp / x.max_hp)
            play.mend(hurt, play.roll(f"{n}d6"))
    elif key == "tireless":
        b.spend(key)
        play.give_temp(b, max(1, play.rng.die(8) + b.mod("wis")))
    elif key == "breath-weapon":
        b.flags["attacks_left"] = attack_count(b) - 1
        _breath(play, b, _target(play, b, target, foe=True), data)
    elif key == "dragons-breath":
        m = next(m for m in play.mods(b) if m["k"] == "breath")
        t = _target(play, b, target, foe=True)
        total = play.roll(m["dice"])
        for f in play.caught(b, {"shape": "cone", "size": 15}, t.pos, True):
            ok = play.save(f, "dex", m["dc"] - play.cover(b, f) % 99, "magic")
            kind = play._best_type(f, {"type": m["types"][0], "types": m["types"]})
            play.hurt(f, [(total // (2 if ok else 1), kind)], b, magic=True)


def _scroll(
    play: Play, b: Body, name: str, it: Item, target: str | None, data: dict[str, Any]
) -> None:
    """A Spell Scroll: for one who has the spell on a list of their own, and a check if it is of a
    higher level than they can cast. Spent either way."""
    s = spell(next(iter(it.spells)))
    own = ch.levels(b.sheet)
    lists = [c for c in own if c in ch.CASTING and s.id in ch.spell_list(c, own[c])]
    thief = not lists and "use-magic-device" in b.traits  # any scroll, by Intelligence
    if not lists and not thief:
        raise Refused("that scroll is unreadable to you")
    if s.cost not in ("action", "bonus") or not _casts_now(play, b):
        raise Refused(f"{s.name} can't be read in a fight now")
    ids, at = _aim(play, b, s, s.level, target, data)
    _action(b, magic=True) if s.cost == "action" else _bonus(b)
    b.sheet["pack"][name] -= 1
    play.say(f"{b.id} reads {it.name}")
    top = max((ch.known_spells(c, own[c])[2] for c in lists), default=1)
    ability = "arcana" if thief else ch.CASTING[lists[0]]
    if s.level > top and not play.check(b, ability, 10 + s.level):
        play.say("the words come to nothing")
        return
    b.flags["item"] = [it.dc, it.to_hit]
    play.cast(b, s.id, ids, free=True, at=at, opts={"choice": data.get("choice", "")})
    b.flags.pop("item", None)


def _set_going(play: Play, b: Body, name: str, it: Item, target: str | None) -> None:
    """An item that is switched on, or set on someone."""
    charges = b.sheet.setdefault("charges", {})
    if it.charges and charges.get(name, it.charges) <= 0:
        raise Refused(f"{it.name} has nothing left until dawn")
    how = it.active
    t = _target(play, b, target, foe=True) if how.get("foe") else b
    if "act" in how:
        act = Act(id=it.id, name=it.name, **how["act"])
        if not play.approach(b, t, act):
            raise Refused("they are out of reach")
    if how["cost"] != "free":
        _action(b, magic=True) if how["cost"] == "action" else _bonus(b)
    if it.charges:
        charges[name] = charges.get(name, it.charges) - 1
    play.say(f"{b.id} uses {it.name}")
    if "act" in how:
        play.perform(b, act, [t.id])
    elif "ops" in how:
        play.apply(how["ops"], b, t, Act(id=it.id, name=it.name))
    else:
        mods = [{**m, "by": b.id} if m.get("by") == "me" else m for m in how.get("mods", [])]
        got = play.lend(b, t, it.name, mods, _rounds(how["rounds"]))
        got.conditions = list(how.get("conditions", []))


def _intervene(play: Play, b: Body, target: str | None, data: dict[str, Any]) -> None:
    """Divine Intervention: any cleric spell of level 5 or lower, for nothing."""
    sid = str(data.get("spell") or "mass-cure-wounds")
    if not 0 < class_spells("cleric").get(sid, 0) <= 5 or spell(sid).cost == "reaction":
        raise Refused("name a cleric spell of level 1 to 5 as `spell`")
    if not _casts_now(play, b):
        raise Refused("you can't cast a spell now")
    s = spell(sid)
    ids, at = _aim(play, b, s, s.level, target, data)
    b.spend("divine-intervention")
    play.cast(b, sid, ids, free=True, at=at, opts={"choice": data.get("choice", "")})


def _item(play: Play, b: Body, name: str, target: str | None, data: dict[str, Any]) -> None:
    it = item(name)
    if it is None:
        raise Refused(f"{name!r} isn't something the rules know")
    if b.form:
        raise Refused("you can't use what you carry in this shape")
    if it.one_use:
        if b.sheet.get("pack", {}).get(name, 0) <= 0:
            raise Refused(f"you have no {it.name}")
        if it.category == "Scroll":
            _scroll(play, b, name, it, target, data)
            return
        who = _target(play, b, target) if target else b
        if play.team(who) != play.team(b):
            raise Refused(f"{who.id} won't take it from you")
        if who.id != b.id and not play.approach(b, who, weapon_act(b, "unarmed")):
            raise Refused("they are out of reach")
        _bonus(b)
        b.sheet["pack"][name] -= 1
        play.say(f"{b.id} uses {it.name}")
        fake = spell("cure-wounds").model_copy(
            update={"id": "", "name": it.name, "level": 0, "school": "", "scale": {}, "rounds": 600}
        )
        if it.use:
            play.apply(it.use, b, who, fake)
        if it.save:  # a poison: what it does to whoever fails
            ok = play.save(who, it.save["ability"], it.save["dc"], "poisoned")
            if not ok:
                play.apply(it.fail, b, who, fake)
        for sid in list(it.spells)[:1]:
            level = it.levels.get(sid, 0)
            play.cast(b, sid, [who.id], level=level, free=True, opts={"unheld": True})
        if not it.use and not it.spells:
            play.say(it.text)
        return
    if name not in b.sheet.get("items", []):
        raise Refused(f"you have no {it.name}")
    if not _holds(b, name):
        raise Refused(f"{it.name} works only for someone attuned to it")
    if it.active and not data.get("spell"):
        _set_going(play, b, name, it, target)
        return
    charges = b.sheet.setdefault("charges", {})
    left = charges.get(name, it.charges)
    pick = str(data.get("spell") or next(iter(it.spells), ""))
    if pick not in it.spells:
        raise Refused(f"{it.name} casts {', '.join(it.spells) or 'nothing'}")
    s = spell(pick)
    level = base = it.levels.get(pick, s.level)
    if it.most and data.get("level"):
        level = data["level"]
        if not base <= level < base + it.most:
            raise Refused(f"{it.name} casts that at level {base} to {base + it.most - 1}")
    cost = it.spells[pick] + level - base
    if left < cost:
        raise Refused(f"{it.name} has {left} charges left, and that takes {cost}")
    if not _casts_now(play, b):
        raise Refused("you can't cast a spell now, from a slot or from a thing")
    ids, at = _aim(play, b, s, level, target, data)
    _action(b, magic=True)
    charges[name] = left - cost
    if it.dc or it.to_hit:  # the item's own numbers, not its bearer's
        b.flags["item"] = [it.dc, it.to_hit]
    play.cast(b, pick, ids, level=level, free=True, at=at, opts={"form": data.get("form", "")})
    b.flags.pop("item", None)


def _flee(play: Play, b: Body) -> None:
    """Runs for the edge of the ground. Off it, the fight is behind them."""
    b.dash += play.speed(b)
    seen = play.reachable(b, play.left(b))
    n = grid.SIZE[b.size]
    edge = [
        c
        for c in seen
        if (c[0] == 0 or c[1] == 0 or c[0] + n >= grid.WIDTH or c[1] + n >= grid.HEIGHT)
        and play._empty(b, c)
    ]
    play.say(f"{b.id} runs")
    if edge:
        to = min(edge, key=lambda c: (seen[c][0], c))
        play.walk(b, to, play.left(b))
        if b.up and b.pos == to:
            b.fled = True
            play._let_go(b)
            play.say(f"{b.id} gets away")
        return
    foes = sorted(play.foes(b), key=lambda f: play.gap(b, f))
    if foes:
        play.run_from(b, foes[0], play.left(b))
    if b.up and not b.fled:
        play.say(f"{b.id} isn't clear yet")


PLAIN = {"end", "move", "end-spell", "release", "drop-prone", "stand", "attack", "offhand", "again",
         "move-spell", "grapple", "shove", "push", "dash", "disengage", "dodge", "hide", "search",
         "help", "escape", "flee"}  # fmt: skip


USES = {*BONUS_USES, *ACTION_USES, "quick-dash", "sacred-weapon", "dragons-breath", "action-surge",
        "superior-defense", "spell-to-points", "font-of-inspiration",
        "wild-resurgence"}  # fmt: skip


def well_formed(play: Play, b: Body, raw: Any) -> None:
    """Whether a step is one at all, whatever the dice do before it is reached."""
    if not isinstance(raw, dict) or not isinstance(raw.get("kind"), str):
        raise Refused("it needs a `kind`")
    if more := [str(k)[:40] for k in raw if k not in ("kind", "target_id", "data")]:
        raise Refused(f"a step has `kind`, `target_id` and `data`, not {more[0]!r}")
    kind, target = raw["kind"], raw.get("target_id")
    if kind == "turn":
        raise Refused("a turn can't hold a turn")
    if target is not None and not isinstance(target, str):
        raise Refused("`target_id` is one id")
    if target is not None and target not in play.st.bodies:
        raise Refused(f"no one called {target!r} is in this fight")
    data = options(raw.get("data") or {})
    what, _, name = kind.partition(":")
    weapon = data.get("weapon", "unarmed")
    if b.sheet.get("classes") and not b.form and weapon not in ("unarmed", *b.sheet["weapons"]):
        raise Refused(f"you aren't carrying a {weapon.replace('-', ' ')}")
    _meta(b, data)
    if kind in PLAIN or (what == "act" and name) or (what == "use" and name in USES):
        return
    if what == "cast":
        if name in spells_of(b):
            return
        raise Refused(f"you can't cast {name.replace('-', ' ')}")
    if what == "item" and (it := item(name)) is not None:
        if name not in (*b.sheet.get("pack", {}), *b.sheet.get("items", []), "goodberry"):
            raise Refused(f"you have no {it.name}")
        return
    raise Refused(f"{kind!r} isn't something to do in a fight")


__all__ = ["class_spells", "legal", "monster_sheet", "stat_of", "step", "two_handed"]
