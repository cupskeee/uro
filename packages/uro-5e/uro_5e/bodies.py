"""Someone in a fight: a player's character or a stat block, in one shape."""

from __future__ import annotations

import re
from typing import Any

from pydantic import BaseModel, Field

from uro_5e import character as ch
from uro_5e.compile import CONDITIONS, DAMAGE, Act, Stat, area_of, compile_action, spell
from uro_5e.compile import monster as stat_of
from uro_5e.content import cr_value, slug, table
from uro_5e.foes import block, key_of
from uro_5e.items import worn

Mod = dict[str, Any]
REACTIONS = {
    "opportunity": True,
    "shield": True,
    "counterspell": True,
    "uncanny-dodge": True,
    "hellish-rebuke": True,
    "deflect-attacks": True,
    "retaliation": True,
    "cutting-words": True,
    "stones-endurance": True,
    "storms-thunder": True,
    "indomitable": True,
    "smite": "crit",
    "stunning-strike": True,
    "inspiration": True,
    "parry": True,
}


class Eff(BaseModel):
    """Something lasting on a creature: conditions, modifiers, and how it ends."""

    id: int
    name: str
    source: str = ""
    conditions: list[str] = Field(default_factory=list)
    mods: list[Mod] = Field(default_factory=list)
    ends: dict[str, Any] = Field(default_factory=dict)  # {edge, who, skip}
    rounds: int = 0
    save: dict[str, Any] | None = None
    when: str = ""  # each | next | three
    tally: list[int] = Field(default_factory=lambda: [0, 0])
    then: list[dict[str, Any]] = Field(default_factory=list)
    on_damage: str = ""  # ends | save
    on_act: bool = False
    escape: dict[str, Any] | None = None
    conc: str = ""
    spell: str = ""
    level: int = 0
    link: int = 0
    flees: bool = False
    unseen: bool = False  # its save comes only out of the source's sight
    dominated: bool = False


class Body(BaseModel):
    id: str
    owner: str
    name: str = ""
    team: str
    is_pc: bool = False
    sheet: dict[str, Any] = Field(default_factory=dict)
    monster: str = ""
    change: dict[str, Any] = Field(default_factory=dict)  # what sets it apart from its stat block
    kind: str = "humanoid"
    level: int = 1
    size: str = "medium"
    pos: tuple[int, int] = (0, 0)
    hp: int = 1
    max_hp: int = 1
    temp: int = 0
    ac: int = 10
    speeds: dict[str, int] = Field(default_factory=lambda: {"walk": 30})
    abilities: dict[str, int] = Field(default_factory=dict)
    saves: dict[str, int] = Field(default_factory=dict)
    skills: dict[str, int] = Field(default_factory=dict)
    pb: int = 2
    init_bonus: int = 0
    passive: list[Mod] = Field(default_factory=list)
    traits: list[str] = Field(default_factory=list)
    effects: list[Eff] = Field(default_factory=list)
    uses: dict[str, int] = Field(default_factory=dict)  # a stat block's spent-by-day acts
    spent: list[str] = Field(default_factory=list)  # recharge acts waiting for their roll
    exhaustion: int = 0
    dead: bool = False
    stable: bool = False
    deaths: list[int] = Field(default_factory=lambda: [0, 0])
    fled: bool = False
    out: bool = False  # knocked out, not killed: the fight is over for them
    init: int = 0
    gone: bool = False  # a summoned creature that has left
    conc: dict[str, Any] = Field(default_factory=dict)  # {spell, level, targets, rounds}
    summoner: str = ""
    summon: dict[str, Any] = Field(default_factory=dict)
    own_acts: list[Act] = Field(default_factory=list)  # a summoned stat block's own
    form: dict[str, Any] = Field(default_factory=dict)  # what it was before it changed shape
    # this turn
    action: int = 0
    bonus: int = 0
    reaction: bool = True
    moved: float = 0
    dash: int = 0
    flags: dict[str, Any] = Field(default_factory=dict)
    legendary: int = 0

    @property
    def stat(self) -> Stat:
        """What its stat block can do."""
        return stat_of(self.monster, key_of(self.change))

    @property
    def up(self) -> bool:
        return self.hp > 0 and not (self.dead or self.fled or self.gone or self.out)

    @property
    def here(self) -> bool:
        """Still on the ground, standing or dying."""
        return not (self.dead or self.fled or self.gone)

    def mod(self, ability: str) -> int:
        lent = [m["v"] for e in self.effects for m in e.mods
                if m["k"] == "score" and m["ability"] == ability]  # fmt: skip
        return (max([self.abilities.get(ability, 10), *lent]) - 10) // 2

    def has(self, feature: str) -> bool:
        return feature in self.traits

    def use_of(self, key: str) -> int:
        return int(
            (self.sheet.get("uses", {}) if self.sheet.get("classes") else self.uses).get(key, 0)
        )

    def spend(self, key: str, n: int = 1) -> None:
        box = self.sheet["uses"] if self.sheet.get("classes") else self.uses
        box[key] = max(0, box.get(key, 0) - max(0, n))


def _speeds(text: str) -> dict[str, int]:
    out = {"walk": 0}
    for part in text.split(","):
        if m := re.search(r"(?:(Fly|Swim|Climb|Burrow) )?(\d+) ft", part):
            key = (m[1] or "walk").lower()
            out[key] = max(out.get(key, 0), int(m[2]))
    return out


def _types(text: str, k: str) -> list[Mod]:
    out: list[Mod] = [{"k": k, "type": t.lower()} for t in re.findall(DAMAGE, text)]
    if k == "immune":
        out += [{"k": "condition_immune", "name": c.lower()} for c in re.findall(CONDITIONS, text)]
        if "Exhaustion" in text:
            out.append({"k": "condition_immune", "name": "exhaustion"})
    return out


def monster_sheet(
    monster_id: str, count: int = 1, change: dict[str, Any] | None = None
) -> dict[str, Any]:
    row = block(monster_id, change)
    return ({"change": change} if change else {}) | {
        "kind": "monster",
        "monster": monster_id,
        "count": count,
        "hps": [row["hp"]] * count,
        "max_hp": row["hp"],
        "hp": row["hp"],
        "uses": {},
        "conditions": [],
        "dead": False,
    }


def from_monster(
    monster_id: str,
    body_id: str,
    owner: str,
    team: str,
    *,
    name: str = "",
    hp: int | None = None,
    change: dict[str, Any] | None = None,
) -> Body:
    row = block(monster_id, change)
    passive = [
        *_types(row.get("resistances", ""), "resist"),
        *_types(row.get("vulnerabilities", ""), "vulnerable"),
        *_types(row.get("immunities", ""), "immune"),
    ]
    # a trait a world lent from another creature goes by that one's name in the rules (D-163)
    traits = [slug(t.get("rule", t["name"])) for t in row.get("traits", [])]
    if m := re.search(r"Blindsight (\d+)", row.get("senses", "")):
        passive.append({"k": "blindsight", "v": int(m[1])})
    if re.search(r"Truesight", row.get("senses", "")):
        passive.append({"k": "see_invisible"})
    for t in row.get("traits", []):
        passive += _trait(slug(t.get("rule", t["name"])), t["text"])
    skills = {
        slug(k): int(v.replace("−", "-"))
        for k, v in re.findall(r"([A-Z][\w ]+?) ([+−-]\d+)", row.get("skills", ""))
    }
    uses = {}
    stat = stat_of(monster_id, key_of(change))
    for act in (*stat.actions, *stat.bonus, *stat.reactions, *stat.legendary):
        if act.uses:
            uses[act.id] = act.uses
    for sid, n in stat.casting.get("spells", {}).items():
        if n:
            uses[f"spell:{sid}"] = n
    for t in row.get("traits", []):
        if m := re.search(r"(\d)/Day", t.get("note", "")):
            uses[slug(t.get("rule", t["name"]))] = int(m[1])
    size = re.findall(r"tiny|small|medium|large|huge|gargantuan", row["size"].lower())
    return Body(
        id=body_id,
        owner=owner,
        name=name or row["name"],
        team=team,
        monster=monster_id,
        change=change or {},
        kind=re.sub(r"^swarm of tiny (\w+?)s?$", r"\1", row["type"].lower()),
        level=max(1, int(cr_value(row["cr"]))),
        size=size[0] if size else "medium",
        hp=row["hp"] if hp is None else hp,
        max_hp=row["hp"],
        ac=row["ac"],
        speeds=_speeds(row["speed"]),
        abilities=dict(row["abilities"]),
        saves=dict(row["saves"]),
        skills=skills,
        pb=row["pb"],
        init_bonus=row["initiative"],
        passive=passive,
        traits=traits,
        uses=uses,
        legendary=stat.legendary_uses,
    )


def _trait(name: str, text: str) -> list[Mod]:
    """What a stat block's trait does all the time, or on a cue."""
    if name == "magic-resistance":
        return [{"k": "adv", "on": "save_vs:magic"}]
    if name == "pack-tactics":
        return [{"k": "pack"}]
    if name == "regeneration":
        m = re.search(r"regains (\d+) Hit Points", text)
        stops = [t.lower() for t in re.findall(DAMAGE, text)]
        return [{"k": "regen", "v": int(m[1]) if m else 5, "stops": stops}]
    if name == "undead-fortitude":
        return [{"k": "undead_fortitude"}]
    if name in ("evasion", "flyby", "agile"):
        return [{"k": "evasion" if name == "evasion" else "no_provoke"}]
    if name in ("bloodied-fury", "bloodied-frenzy"):
        return [{"k": "adv", "on": "attack", "if": "bloodied"}]
    if "Saving Throw:" in text:
        act = compile_action({"name": name, "text": text})
        if "underwater" in text:  # the ground is dry land
            return []
        if "area" not in act.target and (area := area_of(text)):
            act.target["area"] = area
        if near := re.search(r"within (\d+) feet", text):
            act.target.setdefault("range", int(near[1]))
        when = (
            "dies"
            if re.search(r"when it dies|explodes|when the [\w ]+ dies", text)
            else "start"
            if re.search(r"starts its turn", text)
            else "own_end"
            if re.search(r"at the end of (?:each of )?(?:the|its) ", text)
            else ""
        )
        if when and act.save and act.save.get("dc"):
            return [{"k": "aura", "when": when, "act": act.model_dump()}]
    m = re.search(rf"\((\d+d\d+(?: [+] \d+)?)\) ({DAMAGE}) damage", text.replace("−", "-"))
    if m:
        burn = {"dice": m[1].replace(" ", ""), "type": m[2].lower()}
        if re.search(r"(?:hits? it|touches|hits the \w+)[^.]*melee|melee attack", text):
            return [{"k": "thorns", **burn}]
        if m2 := re.search(
            r"end of each of [^.]*turns?, each creature(?: of [\w’ -]+? choice)? in an? "
            r"(\d+)-foot Emanation",
            text,
        ):
            return [{"k": "burn_aura", "feet": int(m2[1]), **burn}]
    if m := re.search(r"Absorption|absorb", name.title()):
        pass
    if (
        (
            m := re.search(
                rf"subjected to ({DAMAGE}) damage, (?:it|the \w+) (?:instead )?regains|{DAMAGE}",
                text,
            )
        )
        and "absorption" in name
        and m[1]
    ):
        return [{"k": "absorb", "type": m[1].lower()}]
    return []


# --- characters ------------------------------------------------------------------------------


def passives(sheet: dict[str, Any]) -> list[Mod]:
    """What a character's species, class, feats, gear and invocations do all the time."""
    has, own, pb = ch.features(sheet), ch.levels(sheet), ch.proficiency(sheet)
    a = {k: ch.mod(v) for k, v in sheet["abilities"].items()}
    out: list[Mod] = []
    add = out.append
    species, lineage = sheet.get("species"), sheet.get("lineage", "")
    if species == "dwarf":
        out += [{"k": "resist", "type": "poison"}, {"k": "adv", "on": "save_vs:poisoned"}]
    if species == "gnome":
        out += [{"k": "adv", "on": f"save:{x}"} for x in ("int", "wis", "cha")]
    if species == "elf":
        add({"k": "adv", "on": "save_vs:charmed"})
        add({"k": "no_sleep"})
    if species == "halfling":
        out += [{"k": "adv", "on": "save_vs:frightened"}, {"k": "lucky"}]
    if species == "dragonborn":
        add({"k": "resist", "type": ch.DRAGON[lineage]})
    if species == "tiefling":
        add({"k": "resist", "type": ch.LEGACY[lineage]})
    if species == "goliath":
        add({"k": "adv", "on": "escape"})
    if "danger-sense" in has:
        add({"k": "adv", "on": "save:dex"})
    if has & {"feral-instinct", "remarkable-athlete"}:
        add({"k": "adv", "on": "initiative"})
    if "remarkable-athlete" in has:
        add({"k": "adv", "on": "check:athletics"})
    if "improved-critical" in has:
        add({"k": "crit", "v": 18 if "superior-critical" in has else 19, "when": "weapon"})
    if "evasion" in has:
        add({"k": "evasion"})
    if "elusive" in has:
        add({"k": "elusive"})
    if "survivor" in has:
        out += [
            {"k": "adv", "on": "death"},
            {"k": "death_good", "v": 18},
            {"k": "regen", "v": 5 + a["con"], "bloodied": True},
        ]
    if "natures-ward" in has:
        ward = ch.LANDS[ch.land(sheet)][0]
        out += [{"k": "condition_immune", "name": "poisoned"}, {"k": "resist", "type": ward}]
    if "elemental-affinity" in has:
        kind = sheet["options"].get("elemental-affinity", "fire")
        add({"k": "resist", "type": kind})
        add({"k": "affinity", "type": kind, "v": a["cha"]})
    if "fiendish-resilience" in has:
        add({"k": "resist", "type": sheet["options"].get("fiendish-resilience", "fire")})
    if "empowered-evocation" in has:
        add({"k": "evoker", "v": a["int"]})
    if "potent-cantrip" in has:
        add({"k": "potent"})
    if "eldritch-mind" in sheet.get("invocations", []):
        add({"k": "adv", "on": "concentration"})
    if "boon-of-truesight" in has:
        add({"k": "see_invisible"})
    if "boon-of-irresistible-offense" in has:
        add({"k": "ignore_resist"})
    if "boon-of-combat-prowess" in has:
        add({"k": "peerless"})
    if own.get("barbarian", 0) >= 18:
        add({"k": "might"})
    if "grappler" in has:
        add({"k": "adv_vs_grappled"})
    if own.get("ranger", 0) >= 13:
        add({"k": "steady_mark"})
    if own.get("ranger", 0) >= 18:
        add({"k": "blindsight", "v": 30})
    if "devils-sight" in sheet.get("invocations", []):
        add({"k": "sense", "name": "darkvision", "v": 120})
    if own.get("paladin", 0) >= 6:
        feet = 30 if own["paladin"] >= 18 else 10
        gifts: list[Mod] = [{"k": "save", "v": max(1, a["cha"])}]
        if own["paladin"] >= 10:
            gifts.append({"k": "condition_immune", "name": "frightened"})
        if own["paladin"] >= 7:
            gifts.append({"k": "condition_immune", "name": "charmed"})
        add({"k": "ally_aura", "feet": feet, "mods": gifts, "only": "aura-of-protection"})
    if "defense" in sheet["style"] and sheet.get("armor"):
        add({"k": "ac", "v": 1})
    if "alert" in has:
        add({"k": "initiative", "v": pb})
    for it in worn(sheet):
        out += [m for m in it.mods if m["k"] not in ("score", "score_up")]
    return out


def scores(sheet: dict[str, Any]) -> dict[str, int]:
    out = dict(sheet["abilities"])
    for it in worn(sheet):
        for m in it.mods:
            if m["k"] == "score":
                out[m["ability"]] = max(out[m["ability"]], m["v"])
            elif m["k"] == "score_up":
                out[m["ability"]] += m["v"]
    return out


def training(sheet: dict[str, Any]) -> set[str]:
    """The armour a character is trained in: light, medium, heavy, shield."""
    out: set[str] = set()
    for i, name in enumerate(ch.levels(sheet)):
        text = table("classes")[name]["traits"]["Armor Training"].lower()
        got = {w for w in ("light", "medium", "heavy", "shield") if w in text}
        if i:  # a later class teaches less
            got = {"shield"} if name == "barbarian" else got - {"heavy"}
        out |= got
    own = ch.levels(sheet)
    if "cleric" in own and sheet["options"].get("divine-order") == "protector":
        out.add("heavy")
    if "druid" in own and sheet["options"].get("primal-order") == "warden":
        out.add("medium")
    return out


def armor_class(sheet: dict[str, Any], a: dict[str, int]) -> int:
    own, dex = ch.levels(sheet), ch.mod(a["dex"])
    row = table("armor").get(sheet.get("armor") or "")
    if row:
        cap = 9 if row["dex_max"] is None else row["dex_max"]
        ac = row["ac"] + (min(dex, cap) if row["dex"] else 0)
    else:
        ways = [10 + dex]
        if "barbarian" in own:
            ways.append(10 + dex + ch.mod(a["con"]))
        if "monk" in own and not sheet.get("shield"):
            ways.append(10 + dex + ch.mod(a["wis"]))
        if own.get("sorcerer", 0) >= 3:
            ways.append(10 + dex + ch.mod(a["cha"]))
        if "armor-of-shadows" in sheet.get("invocations", []):
            ways.append(13 + dex)
        ac = max(ways)
    for it in worn(sheet):
        if it.armor and it.plus and row:
            ac += it.plus
    if sheet.get("shield") and "shield" in training(sheet) and not two_handed(sheet):
        ac += 2
    return int(ac)


def two_handed(sheet: dict[str, Any]) -> bool:
    w = table("weapons").get(sheet.get("wielded") or "")
    return bool(w and "Two-Handed" in w["properties"])


def proficient(sheet: dict[str, Any], weapon: dict[str, Any]) -> bool:
    group, props = weapon["group"], weapon["properties"]
    for i, name in enumerate(ch.levels(sheet)):
        if i and name not in ("barbarian", "fighter", "paladin", "ranger"):
            continue  # a later class teaches weapons only if it is a warrior's
        text = table("classes")[name]["traits"]["Weapon Proficiencies"]
        if group.startswith("Simple") and "Simple" in text:
            return True
        if group.startswith("Martial") and "Martial" in text:
            only = re.search(r"that have the (.+?) propert", text)
            if not only or any(p in props for p in re.findall(r"Finesse|Light", only[1])):
                return True
    options, own = sheet["options"], ch.levels(sheet)
    return bool(
        ("cleric" in own and options.get("divine-order") == "protector")
        or ("druid" in own and options.get("primal-order") == "warden")
    )


def unburdened(sheet: dict[str, Any]) -> bool:
    """A monk's arts want no armour and no shield."""
    return not sheet.get("armor") and not sheet.get("shield")


def pact_weapon(sheet: dict[str, Any], weapon_id: str) -> bool:
    w = table("weapons").get(weapon_id)
    return bool(
        w
        and "Melee" in w["group"]
        and weapon_id == sheet.get("wielded")
        and "pact-of-the-blade" in sheet.get("invocations", [])
    )


def from_character(sheet: dict[str, Any], body_id: str, team: str, name: str = "") -> Body:
    a, pb = scores(sheet), ch.proficiency(sheet)
    own, has = ch.levels(sheet), ch.features(sheet)
    first = next(iter(own))
    strong = table("classes")[first]["traits"]["Saving Throw"].lower()
    full = {
        "str": "strength",
        "dex": "dexterity",
        "con": "constitution",
        "int": "intelligence",
        "wis": "wisdom",
        "cha": "charisma",
    }
    good = {k for k, w in full.items() if w in strong}
    if own.get("monk", 0) >= 14:
        good = set(full)
    if own.get("rogue", 0) >= 15:
        good |= {"wis", "cha"}
    saves = {k: ch.mod(v) + (pb if k in good else 0) for k, v in a.items()}
    skills = {}
    for s, ability in ch.SKILLS.items():
        bonus = ch.mod(a[ability])
        if s in sheet["skills"]:
            bonus += pb * (2 if s in sheet["expertise"] else 1)
        elif own.get("bard", 0) >= 2:
            bonus += pb // 2
        for way in (("cleric", "divine-order", "thaumaturge", ("arcana", "religion")),
                    ("druid", "primal-order", "magician", ("arcana", "nature"))):  # fmt: skip
            if way[0] in own and sheet["options"].get(way[1]) == way[2] and s in way[3]:
                bonus += max(1, ch.mod(a["wis"]))
        skills[s] = bonus
    walk = {"goliath": 35}.get(sheet["species"], 35 if sheet.get("lineage") == "wood-elf" else 30)
    armor = table("armor").get(sheet.get("armor") or "")
    if own.get("barbarian", 0) >= 5 and not (armor and armor["group"] == "Heavy"):
        walk += 10
    if own.get("ranger", 0) >= 6 and not (armor and armor["group"] == "Heavy"):
        walk += 10
    if "monk" in own and not armor and not sheet.get("shield"):
        walk += ch.class_row("monk", own["monk"]).get("speed", 0)
    if armor and armor["strength"] > a["str"]:
        walk -= 10
    speeds = {"walk": walk}
    if own.get("ranger", 0) >= 6 or "second-story-work" in has:
        speeds["climb"] = walk
    passive = passives(sheet)
    if armor and armor["group"].lower() not in training(sheet):
        passive += [
            {"k": "dis", "on": f"{t}:{x}"}
            for t in ("attack", "check", "save")
            for x in ("str", "dex")
        ]
        passive.append({"k": "no_spells"})
    if armor and armor["stealth"]:
        passive.append({"k": "dis", "on": "check:stealth"})
    hp = max(0, int(sheet["hp"]))
    body = Body(
        id=body_id,
        owner=body_id,
        name=name,
        team=team,
        sheet=sheet,
        level=ch.total_level(sheet),
        size="small" if sheet["species"] in ("gnome", "halfling") else "medium",
        hp=hp,
        max_hp=ch.effective_max(sheet),
        temp=int(sheet.get("temp", 0)),
        ac=armor_class(sheet, a),
        speeds=speeds,
        abilities=a,
        saves=saves,
        skills=skills,
        pb=pb,
        init_bonus=ch.mod(a["dex"]),
        passive=passive,
        traits=sorted(has),
        exhaustion=int(sheet.get("exhaustion", 0)),
        dead=bool(sheet.get("dead")),
    )
    if sheet.get("max_lost"):  # a drain lasts until a long rest
        body.flags["max_lost"] = int(sheet["max_lost"])
    for i, e in enumerate(sheet.get("lasting", [])):
        body.effects.append(Eff.model_validate({**e, "id": -1 - i}))
    return body


def spell_numbers(body: Body, spell_id: str = "") -> tuple[int, int, int]:
    """Save DC, attack bonus and ability modifier for a spell this body casts."""
    if item := body.flags.get("item"):  # a magic item casting with numbers of its own
        dc, to_hit = item
        return dc or 8 + to_hit, to_hit or dc - 8, 0
    if body.monster and not body.sheet.get("classes"):
        if body.summon.get("dc"):
            return body.summon["dc"], body.summon["bonus"], body.summon["mod"]
        c = body.stat.casting
        ability = c.get("ability") or "cha"
        dc = c.get("dc") or 8 + body.pb + body.mod(ability)
        return dc, c.get("bonus") or dc - 8, body.mod(ability)
    ability = ch.castable(body.sheet).get(spell_id) or next(
        (ch.CASTING[c] for c in ch.levels(body.sheet) if c in ch.CASTING), "cha"
    )
    m = body.mod(ability)
    return 8 + body.pb + m + sorcerous(body, spell_id), body.pb + m, m


def sorcerous(body: Body, spell_id: str) -> bool:
    """Whether Innate Sorcery strengthens this casting: a sorcerer's own spell, while it lasts."""
    if body.flags.get("item") or not any(e.name == "Innate Sorcery" for e in body.effects):
        return False
    return spell_id in ch.spells_as(body.sheet, "sorcerer")


def dice(n: str, plus: int = 0) -> str:
    return f"{n}{plus:+d}" if plus else n


def weapon_act(body: Body, weapon_id: str, *, offhand: bool = False, thrown: bool = False) -> Act:
    """A character's attack with one weapon ("unarmed" for a fist), as an Act."""
    sheet, own = body.sheet, ch.levels(body.sheet)
    monk = own.get("monk", 0) if unburdened(sheet) else 0
    martial_die = ch.class_row("monk", monk)["die"] if monk else ""
    if weapon_id == "unarmed":
        ability = "dex" if monk and body.mod("dex") > body.mod("str") else "str"
        m = body.mod(ability)
        roll = dice(martial_die, m) if monk else str(max(1, 1 + m))
        kind = "force" if monk >= 6 else "bludgeoning"
        claws = next((x for e in body.effects for x in e.mods if x["k"] == "natural_weapons"), None)
        if claws:  # Alter Self
            m = max(m, spell_numbers(body, "alter-self")[2])
            roll, kind = dice(claws["dice"], m), "slashing"
        return Act(
            id="unarmed",
            name="Unarmed Strike",
            attack={
                "kind": "melee",
                "bonus": m + body.pb,
                "reach": 5,
                "range": 0,
                "long": 0,
                "ability": ability,
                "weapon": "unarmed",
                "props": "",
                "mastery": "",
            },
            hit=[{"op": "damage", "dice": roll, "type": kind, "weapon": True}],
            target={"count": 1},
        )
    w = table("weapons")[weapon_id]
    props, melee = w["properties"], "Melee" in w["group"]
    ability = "str" if melee else "dex"
    if (
        "Finesse" in props
        or (monk and melee and (w["group"].startswith("Simple") or "Light" in props))
    ) and (body.mod("dex") > body.mod(ability)):
        ability = "dex"
    pact_blade = pact_weapon(sheet, weapon_id)
    if pact_blade and body.mod("cha") > body.mod(ability):
        ability = "cha"
    die = one_hand = w["damage"]
    both = "Two-Handed" in props or (
        "Versatile" in props and not sheet.get("shield") and not offhand and not thrown
    )
    if m2 := re.search(r"Versatile \((\d+d\d+)\)", props):
        die = m2[1] if both else die
    m = body.mod(ability)
    shillelagh = next(
        (e for e in body.effects if any(x["k"] == "shillelagh" for x in e.mods)), None
    )
    if shillelagh and weapon_id in ("club", "quarterstaff"):
        cast = spell_numbers(body, "shillelagh")[2]
        m = max(m, cast)
        die = ("1d8", "1d10", "1d12", "2d6")[
            (body.level >= 5) + (body.level >= 11) + (body.level >= 17)
        ]
    if (
        monk
        and melee
        and "d" in die
        and int(martial_die.split("d")[1]) > int(die.split("d")[1])
        and die[0] == "1"
    ):
        die = martial_die
    bonus = m + (body.pb if pact_blade or proficient(sheet, w) else 0)
    flat = (
        0
        if "d" not in die
        else m
        if not offhand or m < 0 or "two-weapon-fighting" in sheet["style"]
        else 0
    )
    if "archery" in sheet["style"] and not melee:
        bonus += 2
    extra: list[dict[str, Any]] = []
    changed: dict[str, Any] = {}
    for it in worn(sheet):
        if it.suits(weapon_id) and (it.damage or weapon_id == sheet.get("wielded")):
            bonus += it.plus
            flat += it.plus + it.damage
            kind = w["type"].lower()
            extra += [{**o, "type": kind if o["type"] == "same" else o["type"]} for o in it.hit]
            changed |= it.attack
    reach = 10 if "Reach" in props else 5
    rng = re.search(r"Range (\d+)/(\d+)", props)
    can_throw = "Thrown" in props
    return Act(
        id=weapon_id,
        name=w["name"],
        attack={
            "kind": "ranged" if not melee else "both" if can_throw else "melee",
            "bonus": bonus,
            "reach": reach,
            "range": int(rng[1]) if rng else 0,
            "long": int(rng[2]) if rng else 0,
            "ability": ability,
            "weapon": weapon_id,
            "props": props,
            "both": both,
            # thrown, it is held in one hand
            "thrown": dice(one_hand, flat) if both and can_throw else "",
            "mastery": w["mastery"].lower() if weapon_id in sheet["masteries"] else "",
            **changed,
        },
        hit=[
            {"op": "damage", "dice": dice(die, flat), "type": w["type"].lower(), "weapon": True},
            *extra,
        ],
        target={"count": 1},
    )


def attacks_of(body: Body) -> int:
    has = set(body.traits)
    n = 1
    if "extra-attack" in has:
        n = 2
    if "two-extra-attacks" in has:
        n = 3
    if "three-extra-attacks" in has:
        n = 4
    invocations = body.sheet.get("invocations", [])
    if "thirsting-blade" in invocations and pact_weapon(
        body.sheet, body.sheet.get("wielded") or ""
    ):
        n = max(n, 3 if "devouring-blade" in invocations else 2)
    return n


def spells_of(body: Body) -> dict[str, int]:
    """Every spell a body can cast and the least slot it takes; 0 is at will."""
    if body.sheet.get("classes"):
        return {s: table("spells")[s]["level"] for s in ch.castable(body.sheet)}
    if body.monster:
        c = body.stat.casting
        return {
            s: 0
            for s, n in c.get("spells", {}).items()
            if not n or body.uses.get(f"spell:{s}", 0) > 0
        }
    return {}


def spell_act(spell_id: str) -> Act:
    return spell(spell_id)
