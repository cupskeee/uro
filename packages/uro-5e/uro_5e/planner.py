"""How a creature nobody is playing spends its turn. Every choice weighs what an act is likely to
do against whom it can reach; ties fall the same way each time, so a fight replays."""

from __future__ import annotations

import re
from typing import TYPE_CHECKING, Any

from uro_5e import character as ch
from uro_5e import grid
from uro_5e.bodies import Body, spell_numbers, spells_of, weapon_act
from uro_5e.compile import Act, spell
from uro_5e.compile import monster as stat_of
from uro_5e.content import table

if TYPE_CHECKING:
    from uro_5e.fight import Play

_HARD = {
    "paralyzed": 14,
    "stunned": 13,
    "unconscious": 14,
    "restrained": 7,
    "blinded": 6,
    "frightened": 5,
    "charmed": 5,
    "incapacitated": 9,
    "poisoned": 4,
    "prone": 3,
    "grappled": 3,
    "petrified": 16,
    "banished": 12,
    "deafened": 1,
}


_HELD = ("paralyzed", "petrified", "stunned", "unconscious", "banished", "incapacitated")


def mean(expr: str) -> float:
    total = 0.0
    for sign, n, sides in re.findall(r"([+-]?)(\d+)(?:d(\d+))?", expr.replace(" ", "")):
        got = int(n) * (int(sides) + 1) / 2 if sides else float(n)
        total += -got if sign == "-" else got
    return total


def worth(
    play: Play, a: Body, t: Body, ops: list[dict[str, Any]], act: Act, level: int = 0
) -> float:
    """What a list of ops is worth against a target, in hit points or thereabouts."""
    total = 0.0
    mods = play.mods(t)
    for o in ops:
        if o["op"] == "damage":
            expr = (
                play.cantrip(o["dice"], a)
                if act.school and act.level == 0
                else play.scaled(o["dice"], act, level)
            )
            n = mean(expr) + (spell_numbers(a, act.id)[2] if o.get("mod") else 0)
            kinds = o.get("types") or [o["type"]]
            if all(
                any(m["k"] in ("immune", "absorb") and m["type"] == k for m in mods) for k in kinds
            ):
                n = 0
            elif all(
                any(m["k"] == "resist" and m["type"] in (k, "all") for m in mods) for k in kinds
            ):
                n /= 2
            total += min(n, t.hp + 5.0)
        elif (
            o["op"] == "condition"
            and not play.is_(t, o["name"])
            and not play.immune_to(t, o["name"])
        ):
            total += _HARD.get(o["name"], 2) * min(2.0, t.level / 3 + 0.6)
        elif o["op"] == "mod":
            total += 3 * min(2.0, t.level / 3 + 0.6)
        elif o["op"] in ("kill", "if_hp"):
            total += t.hp if t.hp <= o.get("max_hp", o.get("max", 0)) else 20
        elif o["op"] in ("swallow", "prismatic", "polymorph", "divine_word"):
            total += 20
    return total


def odds_hit(play: Play, a: Body, t: Body, act: Act) -> float:
    atk = act.attack or {}
    bonus = atk.get("bonus")
    if bonus is None:
        bonus = spell_numbers(a, act.id)[1]
    return max(0.05, min(0.95, (21 + bonus - play.ac(t)) / 20))


def odds_fail(play: Play, a: Body, t: Body, act: Act) -> float:
    save = act.save or {}
    dc = save.get("dc") or spell_numbers(a, act.id)[0]
    p = max(0.05, min(0.95, (dc - 1 - t.saves.get(save.get("ability", "con"), 0)) / 20))
    if act.school and any(m["k"] == "adv" and m.get("on") == "save_vs:magic" for m in play.mods(t)):
        p *= p
    return p * (0.4 if t.use_of("legendary-resistance") else 1)


def score(play: Play, a: Body, t: Body, act: Act, level: int = 0) -> float:
    if act.attack:
        n = act.attacks * (
            1 + (a.level >= 5) + (a.level >= 11) + (a.level >= 17) if act.target.get("beams") else 1
        )
        return odds_hit(play, a, t, act) * worth(play, a, t, [*act.hit, *act.fail], act, level) * n
    if act.save:
        p = odds_fail(play, a, t, act)
        full = worth(play, a, t, act.fail, act, level)
        half = any(o["op"] == "half" for o in act.success)
        hurt = worth(play, a, t, [o for o in act.fail if o["op"] == "damage"], act, level)
        return p * full + (1 - p) * hurt * 0.5 * half + worth(play, a, t, act.always, act, level)
    return worth(play, a, t, act.always, act, level) * act.attacks


def _focus(play: Play, a: Body, foes: list[Body]) -> list[Body]:
    """Whom to go for: the near and the nearly beaten first."""
    return sorted(foes, key=lambda f: (play.gap(a, f) // 30, f.hp > 12, play.gap(a, f), f.hp, f.id))


def _spot(play: Play, a: Body, act: Act, foes: list[Body]) -> tuple[grid.Cell | None, float]:
    """Where to put an area so it catches the most of them and none of ours."""
    area = act.target["area"]
    mine = act.target.get("origin") == "self" or (
        area["shape"] in ("cone", "line", "emanation") and not act.target.get("range")
    )
    best: tuple[grid.Cell | None, float] = (None, 0.0)
    friends = [f for f in play.allies(a) if f.id != a.id and f.up]
    spares = act.target.get("who") == "enemy" and (
        not act.school or "of your choice" in act.text or act.zone is not None
    )
    for f in foes:
        if mine:
            cells = play.covered(a, area, f.pos, True)[0]
        else:
            if play.gap(a, f) > max(5, act.target.get("range", 60)):
                continue
            cells = play.covered(a, area, f.pos, False)[0]
        total = 0.0
        for x in foes:
            if any(c in cells for c in grid.cells_of(x.pos, grid.SIZE[x.size])):
                total += score(play, a, x, act)
        if not spares:
            for x in friends:
                if any(c in cells for c in grid.cells_of(x.pos, grid.SIZE[x.size])):
                    total -= 1.5 * score(play, a, x, act)
            if not mine and any(c in cells for c in grid.cells_of(a.pos, 1)):
                total -= 2 * score(play, a, a, act)
        if total > best[1]:
            best = (f.pos, total)
    return best


def multi_plan(b: Body) -> list[list[str]]:
    """The attacks a Multiattack makes, by name (a list of choices for each)."""
    m = stat_of(b.monster).multi
    out: list[list[str]] = [[name] for name, n in m.get("sets", []) for _ in range(n)]
    out += [list(m["mix"])] * m.get("count", 0) if m.get("mix") else []
    return out


def ready(b: Body, act: Act) -> bool:
    return act.id not in b.spent and (not act.uses or b.use_of(act.id) > 0)


def use(b: Body, act: Act) -> None:
    if act.recharge:
        b.spent.append(act.id)
    if act.uses:
        b.spend(act.id)


def turn(play: Play, b: Body) -> None:
    """A whole turn, start to finish (the start has already happened)."""
    if b.hp <= 0:
        play.death_save(b)
        return
    fear = next((e for e in b.effects if e.flees), None)
    other = [e for e in b.effects if e is not fear and {*e.conditions} & {*_HELD}]
    if fear and fear.source in play.st.bodies and not other:  # turned, it can do nothing but run
        b.action = 1
        play.basic(b, "dash")
        play.run_from(b, play.b(fear.source), play.left(b))
        return
    maze = next((e for e in b.effects if e.spell == "maze" and e.escape), None)
    if maze:
        play.escape(b)
        return
    if play.any(
        b, ("incapacitated", "paralyzed", "petrified", "stunned", "unconscious", "banished")
    ):
        play.say(f"{b.id} can't act")
        return
    if any(m["k"] in ("lose_turn", "lose_acts", "indifferent") for m in play.mods(b)):
        play.say(f"{b.id} does nothing")
        return
    if b.is_pc:
        if b.action <= 0 and b.moved >= 9999:  # its confusion was rolled as the turn began
            return
    elif play.confused(b):
        return
    foes = [f for f in play.foes(b) if not play.is_(f, "banished")]
    if not foes:
        return
    if b.summon.get("passive"):
        play.basic(b, "dodge")
        return
    if play.is_(b, "prone"):
        play.stand(b)
    charmer = {e.source for e in b.effects if "charmed" in e.conditions}
    targets = [f for f in foes if f.id not in charmer] or []
    if not targets:
        play.say(f"{b.id} holds back")
        return
    if b.sheet.get("classes") and not b.form:
        _character(play, b, targets)
    else:
        _creature(play, b, targets)


def _creature(play: Play, b: Body, foes: list[Body]) -> None:
    if any(e.escape and "grappled" not in e.conditions for e in b.effects) and not any(
        play.gap(b, f) <= 5 for f in foes
    ):
        b.action -= 1
        play.escape(b)
        return
    order = _focus(play, b, foes)
    first = order[0]
    bonus = stat_of(b.monster).bonus if b.monster and not b.own_acts else []
    one_act = any(m["k"] == "one_act" for m in play.mods(b))
    options: list[tuple[float, str, Any]] = []
    acts = play.acts_of(b)
    for act in acts:
        if not ready(b, act):
            continue
        if act.target.get("area") and act.save:
            spot, value = _spot(play, b, act, foes)
            if spot:
                options.append((value, "area", (act, spot)))
        elif act.save or act.attack:
            for f in order[:3]:
                near = play.reaches(b, f, act) or play.gap(b, f) <= play.left(b) + _far(act)
                having = act.target.get("having")
                if having and not any(play.is_(f, h) for h in having):
                    continue
                if near and not (act.save and f"safe:{act.id}:{b.id}" in f.flags):
                    options.append((score(play, b, f, act), "act", (act, f)))
    plan = (
        multi_plan(b)
        if b.monster and not b.own_acts
        else [[acts[0].name]] * b.summon.get("multi", 1)
        if acts
        else []
    )
    if plan:
        total = 0.0
        for names in plan:
            values = [score(play, b, first, x) for x in acts if x.name in names and x.attack]
            total += max(values, default=0)
        extra = [
            x
            for x in acts
            if b.monster and x.name in stat_of(b.monster).multi.get("uses", []) and ready(b, x)
        ]
        total += sum(score(play, b, first, x) for x in extra)
        if total:
            options.append((total, "multi", (plan, first)))
    if not b.own_acts and not play.silenced(b, "fireball"):
        options += _casting(play, b, foes, order)
    options.sort(key=lambda o: -o[0])
    done = False
    for _value, kind, what in options:
        if done:
            break
        b.action = 0
        if kind == "area":
            act, spot = what
            use(b, act)
            play.perform(b, act, [first.id], spot)
            done = True
        elif kind == "act":
            act, f = what
            if play.approach(b, f, act):
                use(b, act)
                play.perform(b, act, [f.id])
                done = True
            elif not b.up:
                return
        elif kind == "multi":
            done = _multi(play, b, what[0], order)
        elif kind == "spell":
            sid, level, ids, spot = what
            if f"spell:{sid}" in b.uses:
                b.spend(f"spell:{sid}")
            play.cast(b, sid, ids, level=level, at=spot, free=True)
            done = True
    if not b.up or play.over():
        return
    if not done:
        play.basic(b, "dash")
        play.approach(b, first, play._melee(b))
    if b.flags.pop("haste", None) and b.up:
        strike = play._melee(b)
        live = [f for f in _focus(play, b, play.foes(b)) if strike and play.reaches(b, f, strike)]
        if live and strike:
            play.attack(b, live[0], strike)
    if one_act:
        return
    for act in bonus:
        if not ready(b, act) or b.bonus <= 0 or not b.up:
            continue
        live = [f for f in _focus(play, b, play.foes(b)) if f.up]
        if not live:
            return
        does = {x["op"] for x in act.ops()}
        if act.save or act.attack:
            if not play.reaches(b, live[0], act) and not act.target.get("area"):
                continue
        elif "take" in does and not does & {"do", "teleport", "heal", "temp", "cast"}:
            _slip(play, b, act, live[0])
            continue
        elif not does & {"do", "teleport", "heal", "temp", "cast"}:
            continue
        b.bonus -= 1
        use(b, act)
        play.perform(b, act, [live[0].id], live[0].pos)


def _stray(play: Play, b: Body) -> bool:
    from uro_5e.steps import stray_mark

    return stray_mark(play, b)


def _slip(play: Play, b: Body, act: Act, foe: Body) -> None:
    """A bonus Dash, Disengage or Hide, when it does some good."""
    can = {x for o in act.ops() if o["op"] == "take" for x in o["actions"]}
    close = play.gap(b, foe) <= 5
    if "disengage" in can and close and play.left(b) >= 10 and b.hp * 2 < b.max_hp:
        b.bonus -= 1
        play.basic(b, "disengage")
        play.run_from(b, foe, play.left(b))
    elif "dash" in can and not close:
        b.bonus -= 1
        play.basic(b, "dash")
        play.approach(b, foe, play._melee(b))
    elif "hide" in can and not close:
        b.bonus -= 1
        play.basic(b, "hide")


def _far(act: Act) -> int:
    atk = act.attack
    if atk is None:
        return int(act.target.get("range", 5) or 5)
    return int(max(atk.get("reach", 5), atk.get("range", 0)))


def _multi(play: Play, b: Body, plan: list[list[str]], order: list[Body]) -> bool:
    acts = {x.name: x for x in play.acts_of(b)}
    struck = False
    for names in plan:
        live = [f for f in order if f.up]
        if not live or not b.up:
            break
        choices = [acts[n] for n in names if n in acts and acts[n].attack]
        if not choices:
            continue
        done = False
        for f in live:
            within = [x for x in choices if play.reaches(b, f, x)]
            best = max(within, key=lambda x: score(play, b, f, x), default=None)
            if best is None:
                melee = max(choices, key=lambda x: score(play, b, f, x))
                if not play.approach(b, f, melee):
                    if not b.up:
                        return True
                    continue
                best = melee
            play.attack(b, f, best)
            struck = done = True
            break
        if not done:
            break
    if b.monster and not b.own_acts:
        for x in stat_of(b.monster).actions:
            if (
                x.name in stat_of(b.monster).multi.get("uses", [])
                and ready(b, x)
                and b.up
                and not play.over()
            ):
                live = [
                    f for f in order if f.up and (x.target.get("area") or play.reaches(b, f, x))
                ]
                if live:
                    use(b, x)
                    play.perform(b, x, [live[0].id], live[0].pos)
                    struck = True
    also = b.summon.get("also")
    if also in {x.id for x in play.acts_of(b)} and not play.over() and b.up:
        x = next(x for x in play.acts_of(b) if x.id == also)
        live = [f for f in order if f.up]
        if live:
            play.perform(b, x, [live[0].id], live[0].pos)
    return struck


def _levels(play: Play, b: Body, sid: str) -> int | None:
    if b.sheet.get("classes") and not b.form:
        return play.slot_for(b, sid, table("spells")[sid]["level"])
    base = table("spells")[sid]["level"]
    return (
        max(base, stat_of(b.monster).casting.get("levels", {}).get(sid, base))
        if b.monster
        else None
    )


def _casting(
    play: Play, b: Body, foes: list[Body], order: list[Body]
) -> list[tuple[float, str, Any]]:
    """The spells worth casting now, with whom or where."""
    out: list[tuple[float, str, Any]] = []
    if any(m["k"] in ("no_magic", "no_spells") for m in play.mods(b)):
        return out
    hurt = b.hp * 2 < b.max_hp
    for sid in spells_of(b):
        act = spell(sid)
        if act.cost not in ("action",) or (act.target.get("summon") and b.conc):
            continue
        level = _levels(play, b, sid)
        if level is None or (act.concentration and b.conc):
            continue
        cost = 1 - 0.03 * level
        if act.target.get("again") and act.target.get("first") is False:
            continue
        if act.target.get("area") and (act.save or act.fail):
            spot, value = _spot(play, b, act, foes)
            if spot:
                out.append(
                    (value * cost * (1.4 if act.zone else 1), "spell", (sid, level, [], spot))
                )
        elif act.attack or act.save or (act.target.get("who") == "enemy" and act.always):
            can = [
                f
                for f in order
                if play.gap(b, f) <= max(5, act.target.get("range", 5)) and play.cover(b, f) < 99
            ]
            can = [f for f in can if not act.target.get("kinds") or f.kind in act.target["kinds"]]
            if can:
                n = act.target.get("count", 1)
                value = sum(score(play, b, f, act, level) for f in can[:n])
                out.append(
                    (value * cost, "spell", (sid, level, [f.id for f in can[:n]], can[0].pos))
                )
        elif act.target.get("summon"):
            out.append((16 * cost, "spell", (sid, level, [], None)))
        elif any(o["op"] == "heal" for o in act.always) and hurt:
            out.append(
                (
                    min(b.max_hp - b.hp, 9.0 * max(1, level)) * 0.9,
                    "spell",
                    (sid, level, [b.id], None),
                )
            )
        elif (
            act.concentration
            and act.target.get("who") == "ally"
            and any(o["op"] == "mod" for o in act.always)
        ):
            friends = [x.id for x in [b, *play.allies(b)] if x.up]
            if sid in (
                "bless",
                "haste",
                "shield-of-faith",
                "greater-invisibility",
                "blur",
                "holy-aura",
            ):
                far = min(play.gap(b, f) for f in foes)
                out.append(
                    (
                        9 + 4 * (far > 30),
                        "spell",
                        (
                            sid,
                            level,
                            list(dict.fromkeys(friends))[: act.target.get("count", 1)],
                            None,
                        ),
                    )
                )
    return out


def _character(play: Play, b: Body, foes: list[Body]) -> None:
    """A character on its own: a fair player's turn, used when nobody chooses."""
    from uro_5e.steps import step

    order = _focus(play, b, foes)
    first = order[0]
    own = ch.levels(b.sheet)
    hurt = b.hp * 3 < b.max_hp

    def try_(kind: str, target: str | None = None, **data: Any) -> bool:
        from uro_5e.fight import Refused

        try:
            step(play, b, kind, target, data)
            return True
        except Refused:
            return False

    if b.use_of("rage") and not play.raging(b):
        try_("use:rage")
    if hurt and b.use_of("second-wind"):
        try_("use:second-wind")
    elif hurt and b.use_of("lay-on-hands"):
        try_("use:lay-on-hands", b.id)
    elif hurt and "healing-word" in spells_of(b):
        try_("cast:healing-word", b.id)
    if not b.conc and b.bonus:
        for sid in ("hunters-mark", "hex", "spiritual-weapon", "shield-of-faith"):
            if sid in spells_of(b) and try_(
                f"cast:{sid}", first.id if sid != "shield-of-faith" else b.id
            ):
                break
    weapons = [weapon_act(b, w) for w in dict.fromkeys([*b.sheet["weapons"], "unarmed"])]
    near = {
        w.id: score(play, b, first, w)
        * (
            1.0
            if play.reaches(b, first, w) or play.gap(b, first) <= play.left(b) + _far(w)
            else 0.2
        )
        for w in weapons
    }
    pick = max(weapons, key=lambda w: (near[w.id], w.id))
    from uro_5e.fight import attack_count

    swing = near[pick.id] * attack_count(b)
    spells = sorted(_casting(play, b, foes, order), key=lambda o: -o[0])
    if spells and spells[0][0] > swing:
        sid, level, ids, spot = spells[0][2]
        data: dict[str, Any] = {"level": level, "targets": ids}
        if spot:
            data["at"] = list(spot)
        if not try_(f"cast:{sid}", ids[0] if ids else None, **data):
            try_("attack", first.id, weapon=pick.id)
    else:
        try_("attack", first.id, weapon=pick.id, reckless=own.get("barbarian", 0) >= 2)
    if b.up and b.use_of("action-surge") and not play.over():
        live = [f for f in order if f.up]
        if live and try_("use:action-surge"):
            try_("attack", live[0].id, weapon=pick.id)
    live = [f for f in _focus(play, b, play.foes(b)) if f.up]
    if live and b.up and b.bonus:
        if own.get("monk"):
            try_("use:flurry", live[0].id) if b.use_of("focus") else try_(
                "use:martial-arts", live[0].id
            )
        elif b.flags.get("again") or b.conc.get("again") == "bonus" or _stray(play, b):
            try_("again", live[0].id)
        else:
            try_("offhand", live[0].id)
    if b.action > 0 and b.up and live:
        play.basic(b, "dodge")


def legendary(play: Play, b: Body) -> None:
    """One legendary action after someone else's turn, when it's worth taking."""
    acts = [
        x for x in stat_of(b.monster).legendary if x.id not in b.flags.get("used_legendary", [])
    ]
    foes = _focus(play, b, play.foes(b))
    best: tuple[float, Act | None, Body | None] = (0.0, None, None)
    for act in acts:
        for f in foes[:2]:
            value = (
                score(play, b, f, act)
                if act.save or act.attack
                else 6.0
                if any(o["op"] in ("do", "cast") for o in act.ops())
                else 0.0
            )
            if value > best[0] and (
                act.target.get("area")
                or play.reaches(b, f, act)
                or any(o["op"] in ("do", "cast") for o in act.ops())
            ):
                best = (value, act, f)
    if best[1] is None or best[2] is None:
        return
    act, f = best[1], best[2]
    b.legendary -= 1
    if (
        any(o["op"] == "once_a_round" for o in act.ops())
        or "can’t take this action again" in act.text
    ):
        b.flags.setdefault("used_legendary", []).append(act.id)
    play.say(f"{b.id} (legendary action)")
    moved, b.moved = b.moved, 0
    play.perform(b, act, [f.id], f.pos)
    b.moved = moved
