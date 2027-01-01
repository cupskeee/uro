"""Player characters: building one, what they are at each level, resting, growing.

A sheet is plain JSON. What can be worked out from the choices on it (proficiency, slots, what a
feature gives) is worked out when it's needed, from the class tables, never stored twice. What play
spends (hit points, slots, uses) is stored.
"""

from __future__ import annotations

import re
from functools import cache
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field
from uro_core.rulesets.base import CharSpecError, SpecProblem
from uro_core.rulesets.rng import Rng

from uro_5e.content import class_spells, find, rows, slug, table, thing

ABILITIES = ("str", "dex", "con", "int", "wis", "cha")
Ability = Literal["str", "dex", "con", "int", "wis", "cha"]
SKILLS = {
    "acrobatics": "dex", "animal-handling": "wis", "arcana": "int", "athletics": "str",
    "deception": "cha", "history": "int", "insight": "wis", "intimidation": "cha",
    "investigation": "int", "medicine": "wis", "nature": "int", "perception": "wis",
    "performance": "cha", "persuasion": "cha", "religion": "int", "sleight-of-hand": "dex",
    "stealth": "dex", "survival": "wis",
}  # fmt: skip
CLASSES = tuple(r["id"] for r in rows("classes"))
SPECIES = ("dragonborn", "dwarf", "elf", "gnome", "goliath", "halfling", "human", "orc", "tiefling")
BACKGROUNDS = ("acolyte", "criminal", "sage", "soldier")
FULL = ("bard", "cleric", "druid", "sorcerer", "wizard")
HALF = ("paladin", "ranger")
CASTING = {
    "bard": "cha", "cleric": "wis", "druid": "wis", "paladin": "cha", "ranger": "wis",
    "sorcerer": "cha", "warlock": "cha", "wizard": "int",
}  # fmt: skip
SUBCLASS = {
    "barbarian": "path-of-the-berserker", "bard": "college-of-lore", "cleric": "life-domain",
    "druid": "circle-of-the-land", "fighter": "champion", "monk": "warrior-of-the-open-hand",
    "paladin": "oath-of-devotion", "ranger": "hunter", "rogue": "thief",
    "sorcerer": "draconic-sorcery", "warlock": "fiend-patron", "wizard": "evoker",
}  # fmt: skip
XP = (0, 300, 900, 2700, 6500, 14000, 23000, 34000, 48000, 64000, 85000, 100000, 120000, 140000,
      165000, 195000, 225000, 265000, 305000, 355000)  # fmt: skip

# the scores each class is best served by (15, 14, 13, 12, 10, 8), what it starts holding, and the
# spells it starts with when the player names none
_ARRAY = {
    "barbarian": "str con dex wis cha int", "bard": "cha dex con wis int str",
    "cleric": "wis con str cha dex int", "druid": "wis con dex int cha str",
    "fighter": "str con dex wis cha int", "monk": "dex wis con str int cha",
    "paladin": "str cha con wis dex int", "ranger": "dex wis con str int cha",
    "rogue": "dex con int wis cha str", "sorcerer": "cha con dex wis int str",
    "warlock": "cha con dex wis int str", "wizard": "int con dex wis cha str",
}  # fmt: skip
_KIT: dict[str, dict[str, Any]] = {
    "barbarian": {"weapons": ["greataxe", "handaxe"], "gold": 15},
    "bard": {"armor": "leather-armor", "weapons": ["dagger"], "gold": 19},
    "cleric": {"armor": "chain-shirt", "shield": True, "weapons": ["mace"], "gold": 7},
    "druid": {"armor": "leather-armor", "shield": True, "weapons": ["sickle", "quarterstaff"], "gold": 9},
    "fighter": {"armor": "chain-mail", "weapons": ["greatsword", "flail", "javelin"], "gold": 4},
    "monk": {"weapons": ["spear", "dagger"], "gold": 11},
    "paladin": {"armor": "chain-mail", "shield": True, "weapons": ["longsword", "javelin"], "gold": 9},
    "ranger": {"armor": "studded-leather-armor", "weapons": ["longbow", "scimitar", "shortsword"], "gold": 7},
    "rogue": {"armor": "leather-armor", "weapons": ["shortsword", "dagger", "shortbow"], "gold": 8},
    "sorcerer": {"weapons": ["spear", "dagger"], "gold": 28},
    "warlock": {"armor": "leather-armor", "weapons": ["sickle", "dagger"], "gold": 15},
    "wizard": {"weapons": ["quarterstaff", "dagger"], "gold": 5},
}  # fmt: skip
_SPELLS = {
    "bard": "vicious-mockery dancing-lights mage-hand minor-illusion / charm-person healing-word dissonant-whispers "
            "hideous-laughter / hold-person invisibility shatter / hypnotic-pattern dispel-magic fear / polymorph "
            "greater-invisibility / mass-cure-wounds hold-monster / irresistible-dance / regenerate / "
            "power-word-stun / power-word-kill",
    "cleric": "sacred-flame guidance thaumaturgy spare-the-dying resistance / bless healing-word guiding-bolt "
              "shield-of-faith cure-wounds / spiritual-weapon hold-person lesser-restoration aid / "
              "spirit-guardians revivify dispel-magic mass-healing-word / banishment guardian-of-faith "
              "death-ward / flame-strike mass-cure-wounds greater-restoration / heal harm / fire-storm "
              "regenerate / holy-aura / mass-heal",
    "druid": "produce-flame druidcraft guidance shillelagh / entangle healing-word faerie-fire thunderwave / "
             "moonbeam flaming-sphere barkskin / call-lightning conjure-animals dispel-magic / ice-storm "
             "polymorph wall-of-fire / insect-plague mass-cure-wounds / sunbeam heal / fire-storm "
             "reverse-gravity / sunburst / storm-of-vengeance",
    "paladin": "/ bless cure-wounds shield-of-faith searing-smite heroism / shining-smite aid "
               "lesser-restoration / revivify dispel-magic daylight / banishment death-ward / "
               "dispel-evil-and-good raise-dead",
    "ranger": "/ hunters-mark cure-wounds ensnaring-strike goodberry entangle / spike-growth "
              "pass-without-trace barkskin / conjure-animals wind-wall / freedom-of-movement stoneskin / "
              "tree-stride commune-with-nature",
    "sorcerer": "fire-bolt light shocking-grasp sorcerous-burst mage-hand ray-of-frost / burning-hands "
                "shield mage-armor magic-missile / scorching-ray misty-step mirror-image / fireball "
                "counterspell haste / wall-of-fire greater-invisibility / cone-of-cold hold-monster / "
                "disintegrate chain-lightning / fire-storm finger-of-death / sunburst / meteor-swarm",
    "warlock": "eldritch-blast chill-touch minor-illusion mage-hand / hex hellish-rebuke charm-person / "
               "misty-step hold-person invisibility / counterspell fear hypnotic-pattern / banishment "
               "dimension-door blight / hold-monster dream",
    "wizard": "fire-bolt ray-of-frost light mage-hand shocking-grasp / magic-missile shield mage-armor "
              "sleep detect-magic burning-hands / misty-step scorching-ray web hold-person / fireball "
              "counterspell haste fly / greater-invisibility polymorph wall-of-fire / cone-of-cold "
              "wall-of-force / disintegrate chain-lightning / finger-of-death delayed-blast-fireball / "
              "power-word-stun sunburst / meteor-swarm",
}  # fmt: skip
_LINEAGES: dict[str, dict[str, tuple[str, ...]]] = {
    "elf": {"drow": ("dancing-lights", "faerie-fire", "darkness"),
            "high-elf": ("prestidigitation", "detect-magic", "misty-step"),
            "wood-elf": ("druidcraft", "longstrider", "pass-without-trace")},
    "tiefling": {"abyssal": ("poison-spray", "ray-of-sickness", "hold-person"),
                 "chthonic": ("chill-touch", "false-life", "ray-of-enfeeblement"),
                 "infernal": ("fire-bolt", "hellish-rebuke", "darkness")},
    "gnome": {"forest-gnome": ("minor-illusion", "speak-with-animals", ""),
              "rock-gnome": ("mending", "", "")},
    "dragonborn": {c: () for c in ("black", "blue", "brass", "bronze", "copper", "gold", "green",
                                   "red", "silver", "white")},
    "goliath": {g: () for g in ("cloud", "fire", "frost", "hill", "stone", "storm")},
}  # fmt: skip
DRAGON = {"black": "acid", "blue": "lightning", "brass": "fire", "bronze": "lightning", "copper": "acid",
          "gold": "fire", "green": "poison", "red": "fire", "silver": "cold", "white": "cold"}  # fmt: skip
LEGACY = {"abyssal": "poison", "chthonic": "necrotic", "infernal": "fire"}
_ALWAYS = {
    "life-domain": {3: "aid bless cure-wounds lesser-restoration", 5: "mass-healing-word revivify",
                    7: "aura-of-life death-ward", 9: "greater-restoration mass-cure-wounds"},
    "oath-of-devotion": {3: "protection-from-evil-and-good shield-of-faith", 5: "aid zone-of-truth",
                         9: "beacon-of-hope dispel-magic", 13: "freedom-of-movement guardian-of-faith",
                         17: "commune flame-strike"},
    "fiend-patron": {3: "burning-hands command scorching-ray suggestion", 5: "fireball stinking-cloud",
                     7: "fire-shield wall-of-fire", 9: "geas insect-plague"},
    "draconic-sorcery": {3: "alter-self chromatic-orb command dragons-breath", 5: "fear fly",
                         7: "arcane-eye charm-monster", 9: "legend-lore summon-dragon"},
}  # fmt: skip
# a druid's land: what it guards against at level 10, and the spells it gives
LANDS: dict[str, tuple[str, dict[int, str]]] = {
    "arid": ("fire", {3: "fire-bolt blur burning-hands", 5: "fireball", 7: "blight", 9: "wall-of-stone"}),
    "polar": ("cold", {3: "ray-of-frost fog-cloud hold-person", 5: "sleet-storm", 7: "ice-storm", 9: "cone-of-cold"}),
    "temperate": ("lightning", {3: "shocking-grasp sleep misty-step", 5: "lightning-bolt", 7: "freedom-of-movement", 9: "tree-stride"}),
    "tropical": ("poison", {3: "acid-splash ray-of-sickness web", 5: "stinking-cloud", 7: "polymorph", 9: "insect-plague"}),
}  # fmt: skip
_CLASS_ALWAYS = {"paladin": {2: "divine-smite", 5: "find-steed"}, "ranger": {1: "hunters-mark"},
                 "druid": {1: "speak-with-animals"}, "warlock": {9: "contact-other-plane"},
                 "bard": {20: "power-word-heal power-word-kill"}}  # fmt: skip
SCHOLAR = ("arcana", "history", "investigation", "medicine", "nature", "religion")
STYLES = ("archery", "defense", "great-weapon-fighting", "two-weapon-fighting")
ORIGIN_FEATS = ("alert", "magic-initiate", "savage-attacker", "skilled")
METAMAGIC = ("careful", "distant", "empowered", "extended", "heightened", "quickened", "seeking",
             "subtle", "transmuted", "twinned")  # fmt: skip
INVOCATIONS = {"agonizing-blast": 2, "armor-of-shadows": 1, "devils-sight": 2, "eldritch-mind": 1,
               "eldritch-spear": 2, "fiendish-vigor": 2, "pact-of-the-blade": 1, "repelling-blast": 2,
               "thirsting-blade": 5, "lifedrinker": 9, "devouring-blade": 12}  # fmt: skip


MOST_THINGS = 60  # in any list of a spec, and weapons and things carried


class Spec(BaseModel):
    """What a character is made from. Everything left out gets the class's usual choice."""

    model_config = ConfigDict(extra="forbid", populate_by_name=True)

    class_: str = Field("", alias="class", description=f"one of {', '.join(CLASSES)}")
    level: int = Field(1, ge=1, le=20)
    multiclass: dict[str, int] = Field(
        default_factory=dict, description="levels in other classes, beside `level` in the first"
    )
    species: str = Field("human", description=f"one of {', '.join(SPECIES)}")
    lineage: str = Field("", description="an elf's, gnome's or tiefling's lineage, a dragonborn's dragon, a goliath's giant")  # fmt: skip
    background: str = Field("", description=f"one of {', '.join(BACKGROUNDS)}")
    abilities: dict[Ability, int] = Field(
        default_factory=dict, description="scores before the background's increases"
    )
    increases: dict[Ability, int] = Field(
        default_factory=dict, description="the background's increases: +2 and +1, or three +1"
    )
    skills: list[str] = Field(default_factory=list, max_length=MOST_THINGS)
    expertise: list[str] = Field(default_factory=list, max_length=MOST_THINGS)
    feats: list[str] = Field(
        default_factory=list, max_length=MOST_THINGS, description="feats taken for levels, by id"
    )
    raises: list[Ability] = Field(
        default_factory=list, max_length=MOST_THINGS, description="ability points from levels"
    )
    style: str = Field("", description=f"a fighting style: {', '.join(STYLES)}")
    masteries: list[str] = Field(default_factory=list, max_length=MOST_THINGS)
    options: dict[str, str] = Field(
        default_factory=dict, description="a feature's option, by feature"
    )
    metamagic: list[str] = Field(default_factory=list, max_length=MOST_THINGS)
    invocations: list[str] = Field(default_factory=list, max_length=MOST_THINGS)
    cantrips: list[str] = Field(default_factory=list, max_length=MOST_THINGS)
    spells: list[str] = Field(
        default_factory=list, max_length=MOST_THINGS, description="prepared spells, by id"
    )
    arcana: list[str] = Field(
        default_factory=list,
        max_length=MOST_THINGS,
        description="a warlock's Mystic Arcanum: one spell of each level 6 to 9",
    )
    origin_feat: str = Field("", description=f"a human's: {', '.join(ORIGIN_FEATS)}")
    armor: str | None = None
    shield: bool | None = None
    weapons: list[str] = Field(default_factory=list, max_length=MOST_THINGS)
    items: list[str] = Field(
        default_factory=list, max_length=MOST_THINGS, description="magic items and gear, by id"
    )
    # someone out of a stat block instead
    monster: str = Field("", description="a stat block's id, instead of a class")
    count: int = Field(1, ge=1, le=12, description="how many of them act as this one person")


def bad(loc: str, message: str) -> CharSpecError:
    return CharSpecError([SpecProblem(loc=[loc], message=message)])


def mod(score: int) -> int:
    return (score - 10) // 2


# --- what a class gives, read from its table -------------------------------------------------


def _count(cell: str) -> int:
    return 0 if cell == "—" else int(re.sub(r"\D", "", cell) or 0)


@cache
def class_row(name: str, level: int) -> dict[str, Any]:
    """A class's line at `level`, its columns by name."""
    cells = list(table("classes")[name]["table"][level - 1]["columns"])
    num = _count
    names = {
        "barbarian": ("rages", "rage_damage", "masteries"), "bard": ("die", "cantrips", "prepared"),
        "cleric": ("channel", "cantrips", "prepared"), "druid": ("wild_shape", "cantrips", "prepared"),
        "fighter": ("second_wind", "masteries"), "monk": ("die", "focus", "speed"),
        "paladin": ("channel", "prepared"), "ranger": ("favored", "prepared"), "rogue": ("sneak",),
        "sorcerer": ("points", "cantrips", "prepared"),
        "warlock": ("invocations", "cantrips", "prepared", "slots", "slot_level"),
        "wizard": ("cantrips", "prepared"),
    }[name]  # fmt: skip
    out: dict[str, Any] = {}
    for key, cell in zip(names, cells, strict=False):
        out[key] = cell.lower() if key in ("die", "sneak") else num(cell)
    if name in FULL or name in HALF:
        out["spell_slots"] = [num(c) for c in cells[len(names) :]]
    if name in ("rogue", "paladin", "ranger"):
        out["masteries"] = 2
    return out


def levels(sheet: dict[str, Any]) -> dict[str, int]:
    """Levels by class, the one it began with first. The order is kept in `first`, never in the
    object's own: a database gives its keys back in another."""
    own, first = sheet.get("classes", {}), sheet.get("first")
    if first not in own:  # a sheet from before `first` was kept: all there is to go by
        return dict(own)
    return {c: own[c] for c in sorted(own, key=lambda c: (c != first, CLASSES.index(c)))}


def total_level(sheet: dict[str, Any]) -> int:
    return sum(levels(sheet).values()) or 1


def proficiency(sheet: dict[str, Any]) -> int:
    return 2 + (total_level(sheet) - 1) // 4


@cache
def _features(name: str, level: int, subclass: str) -> frozenset[str]:
    return frozenset(
        slug(f["name"])
        for f in table("classes")[name]["features"]
        if f["level"] <= level and (not f["subclass"] or slug(f["subclass"]) == subclass)
    )


def features(sheet: dict[str, Any]) -> frozenset[str]:
    """Every class and subclass feature this character has, by id."""
    out: set[str] = set(sheet.get("feats", []))
    for name, level in levels(sheet).items():
        out |= _features(name, level, sheet.get("subclasses", {}).get(name, ""))
    return frozenset(out)


def slot_table(sheet: dict[str, Any]) -> dict[str, int]:
    """Spell slots by level, with the multiclass rule when two classes cast."""
    own = levels(sheet)
    casters = [c for c in own if c in FULL or c in HALF]
    if not casters:
        return {}
    if len(casters) == 1:
        slots = class_row(casters[0], own[casters[0]])["spell_slots"]
    else:
        level = sum(own[c] if c in FULL else (own[c] + 1) // 2 for c in casters)
        slots = class_row("wizard", min(20, max(1, level)))["spell_slots"]
    return {str(i): n for i, n in enumerate(slots, 1) if n}


def pact(sheet: dict[str, Any]) -> tuple[int, int]:
    """Pact slots and their level."""
    level = levels(sheet).get("warlock", 0)
    row = class_row("warlock", level) if level else {}
    return (row.get("slots", 0), row.get("slot_level", 0))


def signature(sheet: dict[str, Any]) -> list[str]:
    """A wizard's two Signature Spells: level 3, cast once each without a slot."""
    mine = sheet.get("known", {}).get("wizard", {}).get("prepared", [])
    return [s for s in mine if table("spells")[s]["level"] == 3][:2]


def mastered(sheet: dict[str, Any]) -> list[str]:
    """A wizard's Spell Mastery: one level 1 and one level 2 spell, cast at will."""
    if levels(sheet).get("wizard", 0) < 18:
        return []
    mine = [
        s
        for s in sheet.get("known", {}).get("wizard", {}).get("prepared", [])
        if table("spells")[s]["casting_time"].startswith("Action")
    ]
    asked = sheet.get("options", {}).get("spell-mastery", "")
    by = [[s for s in mine if table("spells")[s]["level"] == n] for n in (1, 2)]
    return [next((s for s in g if s in asked), g[0]) for g in by if g]


def resources(sheet: dict[str, Any]) -> dict[str, dict[str, Any]]:
    """What a character can use up: `{id: {max, rest: short|long, back?}}`."""
    own, has, pb = levels(sheet), features(sheet), proficiency(sheet)
    a = {k: mod(v) for k, v in sheet["abilities"].items()}
    out: dict[str, dict[str, Any]] = {}

    def add(key: str, most: int, rest: str = "long", back: int = 0) -> None:
        if most > 0:
            out[key] = {"max": most, "rest": rest, "back": back}

    if n := own.get("barbarian"):
        add("rage", class_row("barbarian", n)["rages"], back=1)
        if "intimidating-presence" in has:
            add("intimidating-presence", 1)
        if n >= 15:
            add("persistent-rage", 1)
    if n := own.get("bard"):
        add("bardic-inspiration", max(1, a["cha"]), "short" if n >= 5 else "long")
    for name in ("cleric", "paladin"):
        if n := own.get(name):
            add(f"channel-divinity-{name}", class_row(name, n)["channel"], back=1)
    if "divine-intervention" in has:
        add("divine-intervention", 1)
    if n := own.get("druid"):
        add("wild-shape", class_row("druid", n)["wild_shape"], back=1)
        if "natural-recovery" in has:
            add("natural-recovery", 1)
            add("circle-casting", 1)
    if n := own.get("fighter"):
        add("second-wind", class_row("fighter", n)["second_wind"], back=1)
        add("action-surge", (n >= 2) + (n >= 17), "short")
        add("indomitable", (n >= 9) + (n >= 13) + (n >= 17))
    if n := own.get("monk"):
        add("focus", class_row("monk", n)["focus"], "short")
        if n >= 2:
            add("uncanny-metabolism", 1)
        if "wholeness-of-body" in has:
            add("wholeness-of-body", max(1, a["wis"]))
    if n := own.get("paladin"):
        add("lay-on-hands", 5 * n)
        if n >= 2:
            add("free:divine-smite", 1)
        if n >= 5:
            add("free:find-steed", 1)
    if n := own.get("ranger"):
        add("free:hunters-mark", class_row("ranger", n)["favored"])
        if n >= 10:
            add("tireless", max(1, a["wis"]))
        if n >= 14:
            add("natures-veil", max(1, a["wis"]))
    if own.get("rogue", 0) >= 20:
        add("stroke-of-luck", 1, "short")
    if n := own.get("sorcerer"):
        add("innate-sorcery", 2)
        add("sorcery-points", class_row("sorcerer", n)["points"])
        if n >= 5:
            add("sorcerous-restoration", 1)
        if n >= 14:
            add("dragon-wings", 1)
        if "dragon-companion" in has:
            add("free:summon-dragon", 1)
    if n := own.get("warlock"):
        if n >= 2:
            add("magical-cunning", 1)
        if n >= 6:
            add("dark-ones-own-luck", max(1, a["cha"]))
        if n >= 9:
            add("free:contact-other-plane", 1)
        if n >= 14:
            add("hurl-through-hell", 1)
        for level, at in ((6, 11), (7, 13), (8, 15), (9, 17)):
            if n >= at:
                add(f"arcanum-{level}", 1)
    if n := own.get("wizard"):
        add("arcane-recovery", 1)
        if n >= 20:
            for spell_id in signature(sheet):
                add(f"free:{spell_id}", 1, "short")
    species, lineage = sheet.get("species", ""), sheet.get("lineage", "")
    if species == "dragonborn":
        add("breath-weapon", pb)
        if total_level(sheet) >= 5:
            add("draconic-flight", 1)
    if species == "dwarf":
        add("stonecunning", pb)
    if species == "goliath":
        add(f"giant:{lineage or 'stone'}", pb)
        if total_level(sheet) >= 5:
            add("large-form", 1)
    if lineage == "forest-gnome":
        add("free:speak-with-animals", pb)
    if species == "orc":
        add("adrenaline-rush", pb, "short")
        add("relentless-endurance", 1)
    if species in ("elf", "tiefling"):
        for spell_id, at in zip(_LINEAGES[species].get(lineage, ())[1:], (3, 5), strict=False):
            if total_level(sheet) >= at:
                add(f"free:{spell_id}", 1)
    for spell_id in sheet.get("initiate", []):
        if table("spells")[spell_id]["level"]:
            add(f"free:{spell_id}", 1)
    if "boon-of-fate" in has:
        add("improve-fate", 1, "short")
    return out


def _given(name: str, level: int, sheet: dict[str, Any]) -> list[str]:
    """What a class and its subclass always have prepared."""
    sub = sheet.get("subclasses", {}).get(name, "")
    always = _ALWAYS.get(sub, {})
    if sub == "circle-of-the-land":
        always = LANDS[land(sheet)][1]
    if sub == "college-of-lore" and level >= 6:
        always = {6: " ".join(discoveries(sheet))}
    return [
        s
        for gives in (_CLASS_ALWAYS.get(name, {}), always)
        for at, ids in gives.items()
        if level >= at
        for s in ids.split()
    ]


def circle_spells(sheet: dict[str, Any]) -> list[str]:
    """A land druid's Circle spells of level 1 or higher."""
    level = levels(sheet).get("druid", 0)
    if sheet.get("subclasses", {}).get("druid") != "circle-of-the-land":
        return []
    return [
        s
        for at, ids in LANDS[land(sheet)][1].items()
        if level >= at
        for s in ids.split()
        if table("spells")[s]["level"]
    ]


def discoveries(sheet: dict[str, Any]) -> list[str]:
    """A lore bard's two Magical Discoveries, from other casters' lists."""
    asked = [s for s in sheet.get("options", {}).get("magical-discoveries", "").split(",") if s]
    return list(dict.fromkeys([*asked, "fireball", "spirit-guardians"]))[:2]


def spells_as(sheet: dict[str, Any], name: str) -> list[str]:
    """The spells a character has as a member of one class."""
    if name not in levels(sheet):
        return []
    known = sheet.get("known", {}).get(name, {"cantrips": [], "prepared": []})
    return [*known["cantrips"], *known["prepared"], *_given(name, levels(sheet)[name], sheet)]


def spell_list(name: str, level: int) -> dict[str, int]:
    """The spells a class chooses among: a bard's reaches further from level 10 (Magical Secrets)."""
    if name != "bard" or level < 10:
        return class_spells(name)
    return {
        **class_spells("wizard"),
        **class_spells("druid"),
        **class_spells("cleric"),
        **class_spells("bard"),
        **{s: 0 for s, n in class_spells("bard").items() if n == 0},
    }


def land(sheet: dict[str, Any]) -> str:
    asked = sheet.get("options", {}).get("land", "")
    return asked if asked in LANDS else "arid"


def _born_with(sheet: dict[str, Any]) -> list[str]:
    given = _LINEAGES.get(sheet.get("species", ""), {}).get(sheet.get("lineage", ""), ())
    out = [
        s
        for s, at in zip(given, (1, 3, 5), strict=False)
        if s and (total_level(sheet) >= at or s == "speak-with-animals")
    ]
    if sheet.get("lineage") == "rock-gnome":
        out.append("prestidigitation")
    return [*out, "thaumaturgy"] if sheet.get("species") == "tiefling" else out


def always_prepared(sheet: dict[str, Any]) -> list[str]:
    out = [s for name, level in levels(sheet).items() for s in _given(name, level, sheet)]
    return list(dict.fromkeys([*out, *_born_with(sheet), *sheet.get("initiate", [])]))


def castable(sheet: dict[str, Any]) -> dict[str, str]:
    """Every spell this character can cast, with the ability it's cast with."""
    if not sheet.get("classes"):
        return {}
    out: dict[str, str] = {}
    own, scores = levels(sheet), sheet["abilities"]

    def have(spell_id: str, ability: str) -> None:
        if spell_id in table("spells"):  # known twice, it's cast the better way
            out[spell_id] = max(out.get(spell_id, ability), ability, key=lambda a: scores[a])

    for name, lists in sheet.get("known", {}).items():
        for spell_id in (*lists["cantrips"], *lists["prepared"]):
            have(spell_id, CASTING[name])
    for spell_id in sheet.get("arcana", []):
        have(spell_id, "cha")
    if "fiendish-vigor" in sheet.get("invocations", []):
        have("false-life", "cha")
    for name, level in own.items():
        for spell_id in _given(name, level, sheet):
            have(spell_id, CASTING[name])
    best = max(("int", "wis", "cha"), key=lambda a: scores[a])
    for spell_id in (*_born_with(sheet), *sheet.get("initiate", [])):
        have(spell_id, best)
    return out


# --- making one ------------------------------------------------------------------------------


def _pick(
    given: list[str], allowed: list[str], n: int, what: str, loc: str, have: list[str] | None = None
) -> list[str]:
    """`n` of what is allowed: what is asked for, then what it `have`s already, then the usual."""
    ids = [slug(g) for g in given]
    wrong = [g for g in ids if g not in allowed]
    if wrong:
        raise bad(loc, f"{', '.join(wrong)}: not among this character's {what}")
    if len(set(ids)) > n:
        raise bad(loc, f"at most {n} {what}")
    kept = [h for h in have or [] if h in allowed]
    return list(dict.fromkeys([*ids, *kept, *allowed]))[:n]


def class_skills(name: str) -> tuple[int, list[str]]:
    text = table("classes")[name]["traits"]["Skill Proficiencies"]
    m = re.search(r"(\d)", text)
    listed = [s for s in SKILLS if re.search(rf"\b{s.replace('-', '.')}\b", text.lower())]
    return int(m[1]) if m else 2, listed or list(SKILLS)


def hit_die(name: str) -> int:
    m = re.search(r"D(\d+)", table("classes")[name]["traits"]["Hit Point Die"])
    return int(m[1]) if m else 8


def known_spells(name: str, level: int) -> tuple[int, int, int]:
    """Cantrips, prepared spells and the highest spell level of a class at `level`."""
    row = class_row(name, level)
    top = row.get("slot_level") or len([n for n in row.get("spell_slots", []) if n])
    return row.get("cantrips", 0), row.get("prepared", 0), top


def extra_cantrips(sheet: dict[str, Any], name: str) -> int:
    """The cantrip a Thaumaturge or a Magician has beyond the class's own."""
    options = sheet.get("options", {})
    return int(
        (name == "cleric" and options.get("divine-order") == "thaumaturge")
        or (name == "druid" and options.get("primal-order") == "magician")
    )


def _spells(
    name: str,
    level: int,
    asked: dict[str, list[str]],
    have: dict[str, list[str]],
    skip: list[str],
    more: int = 0,
) -> tuple[list[str], list[str]]:
    n_cantrips, n_spells, top = known_spells(name, level)
    n_cantrips += more
    listed = spell_list(name, level)
    groups = [g.split() for g in _SPELLS[name].split("/")]
    ours = {s: lv for s, lv in listed.items() if s not in skip}
    first = [s for s in groups[0] if ours.get(s) == 0]
    rest = [s for s, lv in ours.items() if lv == 0 and s not in first]
    got_cantrips = _pick(
        asked["cantrips"], first + rest, n_cantrips, f"{name} cantrips", "cantrips",
        have["cantrips"],
    )  # fmt: skip
    usual = [s for g in groups[1 : top + 1][::-1] for s in g if s in ours]
    # the lower ones keep a place: two of each level before a third of any
    by_level = [[s for s in g if s in ours] for g in groups[1 : top + 1]]
    spread = [g[i] for i in range(4) for g in by_level[::-1] if i < len(g)]
    allowed = [s for s, lv in ours.items() if 0 < lv <= top]
    order = list(dict.fromkeys([*spread, *usual, *allowed]))
    return got_cantrips, _pick(
        asked["prepared"], order, n_spells, f"{name} spells of level 1 to {top}", "spells",
        have["prepared"],
    )  # fmt: skip


_TYPES = ("acid", "bludgeoning", "cold", "fire", "lightning", "necrotic", "piercing", "poison",
          "psychic", "radiant", "slashing", "thunder")  # fmt: skip
# a feature's option: the class that has it, and what may be chosen
OPTIONS: dict[str, tuple[str, tuple[str, ...]]] = {
    "divine-order": ("cleric", ("protector", "thaumaturge")),
    "primal-order": ("druid", ("warden", "magician")),
    "blessed-strikes": ("cleric", ("divine-strike", "potent-spellcasting")),
    "elemental-fury": ("druid", ("primal-strike", "potent-spellcasting")),
    "hunters-prey": ("ranger", ("colossus-slayer", "horde-breaker")),
    "defensive-tactics": ("ranger", ("escape-the-horde", "multiattack-defense")),
    "elemental-affinity": ("sorcerer", ("acid", "cold", "fire", "lightning", "poison")),
    "fiendish-resilience": ("warlock", _TYPES),
    "land": ("druid", tuple(LANDS)),
}
_NAMES = {"spell-mastery": "wizard", "magical-discoveries": "bard", "magic-initiate": ""}


def checked_options(sheet: dict[str, Any], given: dict[str, str]) -> dict[str, str]:
    """A feature's options, for the classes this character has. One named before its level comes is
    kept until then; what nothing reads is refused."""
    out = {}
    for raw, value in given.items():
        key = slug(raw)
        name, among = OPTIONS.get(key, (_NAMES.get(key, "?"), ()))
        if name == "?":
            raise bad("options", f"no feature has an option called {raw!r}")
        if name and name not in levels(sheet):
            raise bad("options", f"{key} is a {name}'s")
        if among:
            pick = slug(value)
            if pick not in among:
                raise bad("options", f"{key}: one of {', '.join(among)}")
            out[key] = pick
            continue
        parts = [slug(p) for p in value.split(",") if p.strip()]
        if key == "spell-mastery":
            listed = {s: n for s, n in class_spells("wizard").items() if n in (1, 2)}
            words = "a level 1 and a level 2 wizard spell, with a comma between"
        elif key == "magical-discoveries":
            top = known_spells("bard", levels(sheet)["bard"])[2]
            lists = {**class_spells("cleric"), **class_spells("druid"), **class_spells("wizard")}
            listed = {s: n for s, n in lists.items() if n <= max(3, top)}
            words = "two cleric, druid or wizard spells you have slots for, with a comma between"
        else:
            if not parts or parts[0] not in _INITIATE:
                raise bad("options", f"{key}: a list ({', '.join(_INITIATE)}), then its spells")
            listed = {s: n for s, n in class_spells(parts[0]).items() if n < 2}
            words = "a list, then two cantrips and a level 1 spell of it, with commas between"
            levels_ = [listed.get(p) for p in parts[1:]]
            if levels_.count(0) > 2 or levels_.count(1) > 1:
                raise bad("options", f"{key}: {words}")
        named = parts[1:] if key == "magic-initiate" else parts
        if any(p not in listed for p in named) or len(named) > (
            3 if key == "magic-initiate" else 2
        ):
            raise bad("options", f"{key}: {words}")
        out[key] = ",".join(parts)
    return out


_INITIATE = ("wizard", "cleric", "druid")


def build(spec: Spec, rng: Rng) -> dict[str, Any]:
    """A sheet from a spec; refuses what the rules don't allow."""
    name = slug(spec.class_ or "fighter")
    if name not in CLASSES:
        raise bad("class", f"{spec.class_!r}: one of {', '.join(CLASSES)}")
    species, lineage = slug(spec.species), slug(spec.lineage)
    if species not in SPECIES:
        raise bad("species", f"{spec.species!r}: one of {', '.join(SPECIES)}")
    if species in _LINEAGES:
        lineage = lineage or next(iter(_LINEAGES[species]))
        if lineage not in _LINEAGES[species]:
            raise bad("lineage", f"{spec.lineage!r}: one of {', '.join(_LINEAGES[species])}")
    elif lineage:
        raise bad("lineage", f"a {species} has none")
    order = _ARRAY[name].split()
    background = (
        slug(spec.background)
        or {"wizard": "sage"}.get(name)
        or next(
            (
                b
                for b in ("soldier", "criminal", "sage", "acolyte")
                if order[0] in _background(b)["abilities"]
            ),
            "soldier",
        )
    )
    if background not in BACKGROUNDS:
        raise bad("background", f"{spec.background!r}: one of {', '.join(BACKGROUNDS)}")
    bg = _background(background)
    scores = {a: s for a, s in zip(order, (15, 14, 13, 12, 10, 8), strict=True)}
    if spec.abilities:
        scores = _scores(
            {**dict.fromkeys(ABILITIES, 8), **{str(k): v for k, v in spec.abilities.items()}}
        )
    raises = dict(spec.increases)
    if not raises:
        best = sorted(bg["abilities"], key=lambda a: order.index(a))
        raises = {best[0]: 2, best[1]: 1}
    if sorted(raises.values()) not in ([1, 2], [1, 1, 1]) or not set(raises) <= set(
        bg["abilities"]
    ):
        raise bad("increases", f"+2 and +1, or three +1, among {', '.join(bg['abilities'])}")
    for a, n in raises.items():
        scores[a] = min(20, scores[a] + n)
    classes = {name: spec.level}
    for other, n in spec.multiclass.items():
        other = slug(other)
        if other not in CLASSES or other == name or n < 1:
            raise bad("multiclass", f"{other!r}: another class, with at least one level")
        classes[other] = n
    if sum(classes.values()) > 20:
        raise bad("multiclass", "at most 20 levels in all")
    if len(classes) > 1:
        for c in classes:
            if problem := multiclass_problem(c, scores):
                raise bad("multiclass", problem)
    n_skills, allowed = class_skills(name)
    n_extra = skill_count({"classes": classes, "species": species}) - n_skills
    have = list(bg["skills"])
    asked = [slug(s) for s in spec.skills if slug(s) not in have]
    wrong = [s for s in asked if s not in SKILLS]
    if wrong:
        raise bad("skills", f"{', '.join(wrong)}: not a skill")
    if len(asked) > n_skills + n_extra:
        raise bad("skills", f"at most {n_skills + n_extra} beside the background's")
    if len([s for s in asked if s not in allowed]) > n_extra:
        raise bad("skills", f"{n_skills} of them from {', '.join(allowed)}")
    skills = list(dict.fromkeys([*have, *asked]))  # the rest are filled in as it grows
    kit = _KIT[name]
    armor = kit.get("armor") if spec.armor is None else slug(spec.armor) or None
    if armor and (armor not in table("armor") or armor == "shield"):
        raise bad("armor", f"{spec.armor!r}: not armour to wear")
    weapons = [slug(w) for w in spec.weapons] or list(kit["weapons"])
    for w in weapons:
        if w not in table("weapons"):
            raise bad("weapons", f"{w!r}: not a weapon")
    from uro_5e.items import item as magic

    for i in spec.items:
        if magic(thing(i)) is None and not find("gear", thing(i)):
            raise bad("items", f"{i!r}: not a thing the rules know")
    sheet: dict[str, Any] = {
        "kind": "character", "classes": classes, "first": name, "species": species, "lineage": lineage,
        "background": background, "abilities": scores, "skills": skills, "expertise": [],
        "subclasses": {}, "feats": [], "feat_log": [], "options": {},
        "style": [], "masteries": [], "metamagic": [], "invocations": [], "initiate": [],
        "cantrips": [], "prepared": [], "armor": armor, "armors": [armor] if armor else [],
        "shield": kit.get("shield", False) if spec.shield is None else spec.shield,
        "weapons": weapons, "wielded": weapons[0], "items": [thing(i) for i in spec.items],
        "attuned": [], "pack": {"potion-of-healing": 1}, "gold": kit["gold"],
        "xp": XP[sum(classes.values()) - 1], "wins": 0, "levels_ready": 0,
        "temp": 0, "exhaustion": 0, "inspiration": species == "human", "conditions": [], "lasting": [],
        "deaths": [0, 0], "dead": False, "rolls": 0,
    }  # fmt: skip
    sheet["options"] = checked_options(sheet, spec.options)
    for i in list(sheet["items"]):  # what is used up once goes in the pack
        if (it := magic(i)) is not None and it.one_use:
            sheet["items"].remove(i)
            sheet["pack"][i] = sheet["pack"].get(i, 0) + 1
        carry(sheet, i)
    feat = bg["feat"]
    sheet["feats"].append(slug(feat.split("(")[0]))
    if "(" in feat:
        initiate(sheet, slug(feat.split("(")[1]))
    wanted = slug(spec.origin_feat)
    if wanted and (species != "human" or wanted not in ORIGIN_FEATS):
        raise bad("origin_feat", f"a human chooses one of {', '.join(ORIGIN_FEATS)}")
    if species == "human":
        wanted = wanted or ("alert" if "alert" not in sheet["feats"] else "savage-attacker")
        take_feat(sheet, wanted)
        sheet["feat_log"].clear()  # the species' gift, not a level's
    _grow(sheet, spec)
    sheet["hp"] = sheet["max_hp"] = max_hp(sheet)
    sheet["hit_dice"] = dict(classes)
    sheet["slots"] = slot_table(sheet)
    sheet["pact"] = pact(sheet)[0]
    sheet["uses"] = {k: r["max"] for k, r in resources(sheet).items()}
    sheet["study"] = dict.fromkeys((c for c in classes if c in CASTING), ANY)
    return sheet


# XP for a low-difficulty fight, by level, for each character (SRD "XP Budget per Character")
LOW_XP = (50, 100, 150, 250, 500, 600, 750, 1000, 1300, 1600, 1900, 2200, 2600, 2900, 3300, 3800,
          4500, 5000, 5500, 6400)  # fmt: skip


def carry(sheet: dict[str, Any], item_id: str) -> None:
    """A magic weapon of a named kind (`weapon-1@longsword`) is that weapon, to wield."""
    base, _, kind = item_id.partition("@")
    if base.startswith("weapon-") and kind and kind not in sheet["weapons"]:
        sheet["weapons"].append(kind)


def plain_start(spec: Spec) -> None:
    """Refuses a start with more than a class could bring: magic, or armour dearer than any kit's."""
    from uro_5e.items import item as magic

    if extra := [i for i in spec.items if magic(thing(i)) is not None]:
        raise bad("items", f"{', '.join(extra)}: what you have comes from the story here")
    row = table("armor").get(slug(spec.armor or ""))
    if row and int(row["cost"].split()[0].replace(",", "")) > 75:
        raise bad("armor", f"{row['name']}: nobody begins with that here")


ANY = 99  # as many prepared spells as it likes


def multiclass_problem(name: str, scores: dict[str, int]) -> str:
    text = table("classes")[name]["traits"]["Primary Ability"].lower()
    need = [a for a in ABILITIES if {"str": "strength", "dex": "dexterity", "con": "constitution",
            "int": "intelligence", "wis": "wisdom", "cha": "charisma"}[a] in text]  # fmt: skip
    ok = (
        any(scores[a] >= 13 for a in need) if " or " in text else all(scores[a] >= 13 for a in need)
    )
    return "" if ok else f"{name} needs 13 in {(' or ' if ' or ' in text else ' and ').join(need)}"


_COST = {8: 0, 9: 1, 10: 2, 11: 3, 12: 4, 13: 5, 14: 7, 15: 9}


def _scores(scores: dict[str, int]) -> dict[str, int]:
    """The standard array, 27 points, or anything rolled on 4d6 (3 to 18)."""
    if any(not 3 <= s <= 18 for s in scores.values()):
        raise bad("abilities", "each score is 3 to 18 before the background's increases")
    return dict(scores)


def points_spent(scores: dict[str, int]) -> int | None:
    """What a set of scores costs of the 27 points; None when points can't buy it."""
    return (
        sum(_COST[s] for s in scores.values()) if all(s in _COST for s in scores.values()) else None
    )


@cache
def _background(name: str) -> dict[str, Any]:
    row = next(r for r in rows("origins") if slug(r["name"]) == name)
    f = {t.split(":", 1)[0]: t.split(":", 1)[1].strip() for t in row["text"] if ":" in t}
    return {
        "abilities": [a[:3].lower() for a in f["Ability Scores"].split(", ")],
        "feat": f["Feat"].split(" (see")[0],
        "skills": [slug(s) for s in f["Skill Proficiencies"].split(" and ")],
    }


def _learn(sheet: dict[str, Any], spec: Spec) -> None:
    """Each class prepares its own spells: what was asked for goes to the class that can have it."""
    own = [c for c in levels(sheet) if c in CASTING]
    given = always_prepared(sheet)
    known = sheet.setdefault("known", {})
    asked = {
        "cantrips": [s for g in spec.cantrips if (s := slug(g)) not in given],
        "prepared": [s for g in spec.spells if (s := slug(g)) not in given],
    }
    share: dict[str, dict[str, list[str]]] = {}
    for key, ids in asked.items():
        left = list(dict.fromkeys(ids))
        for name in own:
            n_cantrips, n_spells, top = known_spells(name, levels(sheet)[name])
            n_cantrips += extra_cantrips(sheet, name)
            n = n_cantrips if key == "cantrips" else n_spells
            listed = spell_list(name, levels(sheet)[name])
            mine = left  # a single class answers for all of it, and says what is wrong with it
            if len(own) > 1:
                fits = range(0, 1) if key == "cantrips" else range(1, top + 1)
                mine = [s for s in left if listed.get(s, -1) in fits][:n]
                left = [s for s in left if s not in mine]
            share.setdefault(name, {})[key] = mine
        if len(own) > 1 and left:
            loc = "cantrips" if key == "cantrips" else "spells"
            raise bad(loc, f"{', '.join(left)}: not among what these classes can have")
    for name in own:
        now = known.setdefault(name, {"cantrips": [], "prepared": []})
        others = [
            s for c, k in known.items() if c != name for s in (*k["cantrips"], *k["prepared"])
        ]
        others += [
            s for c, k in share.items() if c != name for s in (*k["cantrips"], *k["prepared"])
        ]
        skip = [*given, *others]
        have = {k: [s for s in now[k] if s not in skip] for k in ("cantrips", "prepared")}
        now["cantrips"], now["prepared"] = _spells(
            name, levels(sheet)[name], share[name], have, skip, extra_cantrips(sheet, name)
        )
        # a short list may have to share a spell with another class
        n_cantrips, n_spells, top = known_spells(name, levels(sheet)[name])
        n_cantrips += extra_cantrips(sheet, name)
        for key, n, low, high in (("cantrips", n_cantrips, 0, 0), ("prepared", n_spells, 1, top)):
            more = [s for s, lv in class_spells(name).items() if low <= lv <= high]
            more = [s for s in more if s not in given and s not in now[key]]
            now[key] += more[: n - len(now[key])]
    if level := levels(sheet).get("warlock"):
        _arcana(sheet, level, [slug(s) for s in spec.arcana])
    together(sheet)


ARCANA = {6: 11, 7: 13, 8: 15, 9: 17}
_ARCANA = ("circle-of-death", "finger-of-death", "power-word-stun", "foresight")


def _arcana(sheet: dict[str, Any], level: int, asked: list[str]) -> None:
    """Mystic Arcanum: one warlock spell of each level from 6 to 9, cast once a day."""
    have = sheet.setdefault("arcana", [])
    listed = class_spells("warlock")
    if wrong := [s for s in asked if level < ARCANA.get(listed.get(s, 0), 99)]:
        raise bad("arcana", f"{', '.join(wrong)}: not a warlock spell you can have as an arcanum")
    for n, at in ARCANA.items():
        if level >= at:
            mine = [s for s in (*asked, *have, *_ARCANA) if listed.get(s) == n]
            have[:] = [s for s in have if listed.get(s) != n] + mine[:1]


def together(sheet: dict[str, Any]) -> None:
    """The cantrips and prepared spells of every class, in one list each."""
    for key in ("cantrips", "prepared"):
        known = sheet.get("known", {})
        ids = [s for c in levels(sheet) if c in known for s in known[c][key]]
        sheet[key] = list(dict.fromkeys(ids))


def _grow(sheet: dict[str, Any], spec: Spec | None = None) -> None:
    """What the levels a sheet has give it, for whatever the player hasn't said."""
    spec = spec or Spec.model_validate({})
    for name, level in levels(sheet).items():
        if level >= 3:
            sheet["subclasses"][name] = SUBCLASS[name]
        if name == "sorcerer" and level >= 2:
            n = 2 + 2 * (level >= 10) + 2 * (level >= 17)
            sheet["metamagic"] = _pick(
                spec.metamagic,
                ["quickened", "empowered", "heightened", "twinned", *METAMAGIC], n, "Metamagic options", "metamagic",
                sheet["metamagic"],
            )  # fmt: skip
        if name == "warlock":
            allowed = [i for i, at in INVOCATIONS.items() if level >= at]
            n = min(class_row(name, level)["invocations"], len(allowed))
            sheet["invocations"] = _pick(
                spec.invocations, allowed, n, "invocations", "invocations", sheet["invocations"]
            )
        for want, option in (("divine-order", "protector"), ("primal-order", "warden"),
                            ("blessed-strikes", "divine-strike"), ("elemental-fury", "primal-strike"),
                            ("hunters-prey", "colossus-slayer"),
                            ("defensive-tactics", "multiattack-defense")):  # fmt: skip
            if want in features(sheet):
                sheet["options"].setdefault(want, option)
    _learn(sheet, spec)
    if n := sum(class_row(c, lv).get("masteries", 0) for c, lv in levels(sheet).items()):
        allowed = list(dict.fromkeys([*sheet["weapons"], *table("weapons")]))
        sheet["masteries"] = _pick(
            spec.masteries, allowed, n, "weapons", "masteries", sheet["masteries"]
        )
    if n := style_count(sheet):
        usual = ["archery", "defense"] if "ranger" in levels(sheet) else []
        usual += ["defense", "great-weapon-fighting", "two-weapon-fighting", "archery"]
        asked = list(dict.fromkeys([*([slug(spec.style)] if spec.style else []), *sheet["style"]]))
        n += sum(f in STYLES for f in sheet["feats"])
        sheet["style"] = _pick(asked, list(dict.fromkeys(usual)), n, "fighting styles", "style")
    bg = _background(sheet["background"])["skills"]
    skilled = 3 * sheet["feats"].count("skilled")
    fill_skills(sheet, len(bg) + skill_count(sheet) + skilled - len(sheet["skills"]))
    n_expert = 0
    own = levels(sheet)
    n_expert += 2 * (own.get("rogue", 0) >= 1) + 2 * (own.get("rogue", 0) >= 6)
    n_expert += 2 * (own.get("bard", 0) >= 2) + 2 * (own.get("bard", 0) >= 9)
    n_expert += (
        (own.get("ranger", 0) >= 2) + 2 * (own.get("ranger", 0) >= 9) + (own.get("wizard", 0) >= 2)
    )
    if n_expert:
        usual_e = [s for s in ("stealth", "perception", "arcana") if s in sheet["skills"]]
        if tuple(own) == ("wizard",):  # Scholar: one of six, and no other class to choose freely
            usual_e = [s for s in SCHOLAR if s in sheet["skills"]]
            if wrong := [s for s in map(slug, spec.expertise) if s not in SCHOLAR]:
                raise bad("expertise", f"{', '.join(wrong)}: a wizard has one of {SCHOLAR}")
            n_expert = min(n_expert, len(usual_e))
        sheet["expertise"] = _pick(
            spec.expertise, list(dict.fromkeys([*usual_e, *sheet["skills"]])),
            min(n_expert, len(sheet["skills"])), "skills you're proficient in", "expertise",
            sheet["expertise"],
        )  # fmt: skip
    # feats for levels: ability points unless a feat is named
    due = sum(
        1
        for name, level in own.items()
        for f in table("classes")[name]["table"][:level]
        if "Ability Score Improvement" in f["features"] or "Epic Boon" in f["features"]
    )
    asked_f = [slug(f) for f in spec.feats]
    for f in asked_f:
        if f not in table("feats"):
            raise bad("feats", f"{f!r}: not a feat")
        if f.startswith("boon-") and total_level(sheet) < 19:
            raise bad("feats", f"{f} needs level 19")
    if len(asked_f) > due:
        raise bad("feats", f"at most {due} at this level")
    if len(spec.raises) > 2 * (due - len(asked_f)):
        raise bad("raises", f"at most {2 * (due - len(asked_f))} points")
    boons = [f for f in asked_f if f.startswith("boon-")]  # these raise past 20: they come last
    for f in asked_f:
        if f not in boons:
            take_feat(sheet, f)
    order = _ARRAY[next(iter(own))].split()
    asked_r = [str(a) for a in spec.raises]
    while len(sheet["feat_log"]) < due - len(boons):
        boon = bool(boons) or any(f.startswith("boon-") for f in sheet["feats"])
        last = len(sheet["feat_log"]) == due - 1 and len(asked_r) < 2
        if last and total_level(sheet) >= 19 and not boon:
            take_feat(sheet, "boon-of-combat-prowess")
            continue
        at, points = dict(sheet["abilities"]), asked_r[:2]
        del asked_r[:2]
        for a in points:
            at[a] += 1
        while len(points) < 2:
            points.append(next((x for x in order if at[x] < 20), order[0]))
            at[points[-1]] += 1
        take_feat(sheet, "ability-score-improvement", points)
    for f in boons:
        take_feat(sheet, f)
    if own.get("barbarian", 0) >= 20 and not sheet.get("capstone"):
        for a in ("str", "con"):
            sheet["abilities"][a] = min(25, sheet["abilities"][a] + 4)
        sheet["capstone"] = True
    if own.get("monk", 0) >= 20 and not sheet.get("capstone"):
        for a in ("dex", "wis"):
            sheet["abilities"][a] = min(25, sheet["abilities"][a] + 4)
        sheet["capstone"] = True


def take_feat(
    sheet: dict[str, Any],
    feat: str,
    raises: list[str] | None = None,
    skills: list[str] | None = None,
) -> None:
    """A feat's gifts to the sheet, refused when the rules don't let it be taken. `skills` are the
    ones asked for, and those a feat gives are taken out of the list."""
    order = _ARRAY[next(iter(levels(sheet)))].split()

    def up(a: str, top: int = 20) -> None:  # never lowers what something greater has raised
        sheet["abilities"][a] = max(sheet["abilities"][a], min(top, sheet["abilities"][a] + 1))

    if feat == "ability-score-improvement":
        for a in raises or [order[0], order[0]]:
            up(a)
        sheet["feat_log"].append(feat)
        return
    if feat in sheet["feats"] and feat not in ("skilled", "magic-initiate"):
        raise bad("feats", f"{feat}: taken already")
    if feat in STYLES:
        if not style_count(sheet):
            raise bad("feats", f"{feat} needs the Fighting Style feature")
        if feat in sheet["style"]:
            raise bad("feats", f"{feat}: taken already")
        sheet["style"].append(feat)
    if feat == "skilled":
        gain_skills(sheet, 3, list(SKILLS), skills if skills is not None else [])
    if feat == "magic-initiate":
        asked = [s for s in sheet["options"].pop("magic-initiate", "").split(",") if s]
        free = [x for x in _INITIATE if x not in sheet.get("initiate_lists", [])]
        if not free or (asked and asked[0] not in free):
            raise bad("feats", "magic-initiate takes a different spell list each time")
        initiate(sheet, asked[0] if asked else free[0], asked[1:])
    among = {
        "grappler": ("str", "dex"),
        "boon-of-irresistible-offense": ("str", "dex"),
        "boon-of-spell-recall": ("int", "wis", "cha"),
    }.get(feat, ABILITIES)
    if feat == "grappler" and max(sheet["abilities"]["str"], sheet["abilities"]["dex"]) < 13:
        raise bad("feats", "grappler needs 13 in str or dex")
    if feat == "boon-of-spell-recall" and not any(c in CASTING for c in levels(sheet)):
        raise bad("feats", f"{feat} needs the Spellcasting feature")
    if feat.startswith("boon-") or feat == "grappler":
        a = next((x for x in raises or order if x in among), among[0])
        up(a, 30 if feat.startswith("boon-") else 20)
        if feat == "boon-of-irresistible-offense":
            sheet["overwhelming"] = a
    sheet["feats"].append(feat)
    sheet["feat_log"].append(feat)


def initiate(sheet: dict[str, Any], listed: str, asked: list[str] | None = None) -> None:
    """Magic Initiate: two cantrips and a level 1 spell from one class's list."""
    have = [*sheet["initiate"], *sheet.get("cantrips", []), *sheet.get("prepared", [])]
    usual = [s for s in _SPELLS[listed].split() if s != "/" and s not in have]
    cast = list(dict.fromkeys([*(asked or []), *usual]))
    sheet.setdefault("initiate_lists", []).append(listed)
    sheet["initiate"] += [
        *[s for s in cast if table("spells")[s]["level"] == 1][:1],
        *[s for s in cast if table("spells")[s]["level"] == 0][:2],
    ]


def style_count(sheet: dict[str, Any]) -> int:
    own = levels(sheet)
    return (
        (own.get("fighter", 0) >= 1)
        + (own.get("fighter", 0) >= 7)
        + (own.get("paladin", 0) >= 2)
        + (own.get("ranger", 0) >= 2)
    )


def skill_count(sheet: dict[str, Any]) -> int:
    """How many skills the class levels and the species give, beside the background's."""
    own = levels(sheet)
    first = next(iter(own))
    extra = (sheet["species"] in ("human", "elf")) + 3 * (own.get("bard", 0) >= 3)
    extra += own.get("barbarian", 0) >= 3
    extra += sum(c in own and c != first for c in ("bard", "ranger", "rogue"))
    return class_skills(first)[0] + extra


def skill_gifts(sheet: dict[str, Any]) -> list[tuple[int, list[str]]]:
    """What levels give beyond the first class's own skills: how many, and from which list."""
    own = levels(sheet)
    first, out = next(iter(own)), []
    if own.get("barbarian", 0) >= 3:
        out.append((1, class_skills("barbarian")[1]))
    for c in ("ranger", "rogue"):
        if c in own and c != first:
            out.append((1, class_skills(c)[1]))
    if "bard" in own and first != "bard":
        out.append((1, list(SKILLS)))
    if own.get("bard", 0) >= 3:
        out.append((3, list(SKILLS)))
    return out


def gain_skills(sheet: dict[str, Any], n: int, listed: list[str], asked: list[str]) -> None:
    """`n` skills from a list: those asked for (taken out of `asked`), then the usual ones."""
    mine = [s for s in asked if s in listed and s not in sheet["skills"]][:n]
    asked[:] = [s for s in asked if s not in mine]
    usual = [s for s in ("perception", "insight", "athletics", "stealth", "arcana") if s in listed]
    more = [s for s in dict.fromkeys([*usual, *listed]) if s not in (*sheet["skills"], *mine)]
    sheet["skills"] += [*mine, *more][:n]


def fill_skills(sheet: dict[str, Any], n: int) -> None:
    """Gives `n` more skills: from each later gift's own list, then the usual ones of the class."""
    for count, among in skill_gifts(sheet):
        if n > 0 and len(among) < len(SKILLS):
            had = len(sheet["skills"])
            gain_skills(sheet, min(count, n), among, [])
            n -= len(sheet["skills"]) - had
    _, listed = class_skills(next(iter(levels(sheet))))
    usual = [s for s in ("perception", "insight", "athletics", "stealth", "arcana") if s in listed]
    more = [s for s in dict.fromkeys([*usual, *listed, *SKILLS]) if s not in sheet["skills"]]
    sheet["skills"] += more[: max(0, n)]


def max_hp(sheet: dict[str, Any]) -> int:
    """The fixed hit points of the rules: the die at level 1, its average after."""
    con = mod(sheet["abilities"]["con"])
    total = 0
    for i, (name, level) in enumerate(levels(sheet).items()):
        die = hit_die(name)
        total += (die + con if i == 0 else 0) + (level - (i == 0)) * (die // 2 + 1 + con)
    if sheet.get("species") == "dwarf":
        total += total_level(sheet)
    if "draconic-resilience" in features(sheet):
        total += levels(sheet)["sorcerer"]
    return max(total_level(sheet), total) + int(sheet.get("max_hp_bonus", 0))


# --- resting and growing ---------------------------------------------------------------------


def dice_for(sheet: dict[str, Any]) -> Rng:
    """Dice for what is rolled off a beat (a rest, a choice), where the port hands none: seeded from
    the sheet itself, so the same choice on the same sheet always rolls the same."""
    import hashlib
    import json

    sheet["rolls"] = int(sheet.get("rolls", 0)) + 1
    raw = json.dumps(sheet, sort_keys=True).encode()
    return Rng(int.from_bytes(hashlib.sha256(raw).digest()[:8], "big"))


def short_rest(sheet: dict[str, Any], spend: int | None = None) -> dict[str, Any]:
    """An hour: hit dice while they help (or `spend` of them), and what a short rest gives back."""
    rng = dice_for(sheet)
    con = mod(sheet["abilities"]["con"])
    top = effective_max(sheet)
    left = spend if spend is not None else 99
    for name in sorted(sheet["hit_dice"], key=lambda c: (-hit_die(c), c)):
        while sheet["hit_dice"][name] > 0 and left > 0 and sheet["hp"] < top:
            sheet["hit_dice"][name] -= 1
            left -= 1
            sheet["hp"] = min(top, sheet["hp"] + max(1, rng.die(hit_die(name)) + con))
    have = resources(sheet)
    for key, r in have.items():
        now = sheet["uses"].get(key, 0)
        sheet["uses"][key] = r["max"] if r["rest"] == "short" else min(r["max"], now + r["back"])
    sheet["pact"] = pact(sheet)[0]
    if sheet["uses"].get("arcane-recovery"):
        if _recover_slots(sheet, (levels(sheet)["wizard"] + 1) // 2):
            sheet["uses"]["arcane-recovery"] = 0
    if sheet["uses"].get("natural-recovery"):
        if _recover_slots(sheet, (levels(sheet)["druid"] + 1) // 2):
            sheet["uses"]["natural-recovery"] = 0
    if (
        sheet["uses"].get("sorcerous-restoration")
        and sheet["uses"].get("sorcery-points", 0) < have["sorcery-points"]["max"]
    ):
        gain = levels(sheet)["sorcerer"] // 2
        sheet["uses"]["sorcery-points"] = min(
            have["sorcery-points"]["max"], sheet["uses"]["sorcery-points"] + gain
        )
        sheet["uses"]["sorcerous-restoration"] = 0
    if "tireless" in features(sheet) and sheet["exhaustion"]:
        sheet["exhaustion"] -= 1
    sheet["lasting"] = [e for e in sheet["lasting"] if e.get("rounds", 0) > 600]
    sheet["temp"] = sheet.get("temp", 0)
    return sheet


def rite(sheet: dict[str, Any]) -> dict[str, Any]:
    """Magical Cunning: a minute's rite for half a warlock's slots, all of them at level 20."""
    if not sheet["uses"].get("magical-cunning"):
        raise bad("rest", "that rite is done once a day")
    most = pact(sheet)[0]
    back = most if levels(sheet)["warlock"] >= 20 else (most + 1) // 2
    sheet["pact"] = min(most, sheet["pact"] + back)
    sheet["uses"]["magical-cunning"] = 0
    return sheet


def _recover_slots(sheet: dict[str, Any], budget: int) -> bool:
    top, got = slot_table(sheet), False
    for level in range(min(5, budget), 0, -1):
        key = str(level)
        while budget >= level and sheet["slots"].get(key, 0) < top.get(key, 0):
            sheet["slots"][key] = sheet["slots"].get(key, 0) + 1
            budget -= level
            got = True
    return got


def _dawn(sheet: dict[str, Any]) -> None:
    """What magic items get back each day, by their own dice."""
    from uro_5e.items import item

    sheet.get("pack", {}).pop("goodberry", None)  # the day is over, and so are they
    for name, left in list(sheet.get("charges", {}).items()):
        it = item(name)
        if it is None or not it.regain or left >= it.charges:
            continue
        got = it.charges
        if m := re.match(r"(\d+)(?:d(\d+)(?:\+(\d+))?)?$", it.regain):
            got = dice_for(sheet).roll(int(m[1]), int(m[2])) + int(m[3] or 0) if m[2] else int(m[1])
        sheet["charges"][name] = min(it.charges, left + got)


def long_rest(sheet: dict[str, Any]) -> dict[str, Any]:
    if sheet.get("dead"):
        return sheet
    sheet["lasting"] = [e for e in sheet["lasting"] if e.get("rounds", 0) > 4800]
    sheet.pop("max_lost", None)
    sheet["hp"] = effective_max(sheet)
    sheet["temp"] = 0
    sheet["hit_dice"] = dict(levels(sheet))
    sheet["slots"], sheet["pact"] = slot_table(sheet), pact(sheet)[0]
    sheet["uses"] = {k: r["max"] for k, r in resources(sheet).items()}
    sheet["exhaustion"] = max(0, sheet["exhaustion"] - 1)
    _dawn(sheet)
    # a night's study: the whole list anew for some, one spell for others, none for the rest
    sheet["study"] = {
        c: ANY if c in ("cleric", "druid", "wizard") else 1
        for c in levels(sheet)
        if c in ("cleric", "druid", "wizard", "paladin", "ranger")
    }
    sheet["conditions"], sheet["deaths"] = [], [0, 0]
    if sheet["species"] == "human":
        sheet["inspiration"] = True
    return sheet


def effective_max(sheet: dict[str, Any]) -> int:
    extra = sum(
        m.get("v", 0)
        for e in sheet.get("lasting", [])
        for m in e.get("mods", [])
        if m["k"] == "max_hp"
    )
    return max(1, int(sheet["max_hp"]) + int(extra) - int(sheet.get("max_lost", 0)))


def level_up(sheet: dict[str, Any], name: str, answer: dict[str, Any]) -> dict[str, Any]:
    """One more level in `name`, with the answers a level asks for (or the usual ones)."""
    name = slug(name) or next(iter(levels(sheet)))
    if name not in CLASSES:
        raise bad("class", f"one of {', '.join(CLASSES)}")
    if total_level(sheet) >= 20:
        raise bad("class", "level 20 is the last")
    if name not in levels(sheet):
        for c in (*levels(sheet), name):
            if problem := multiclass_problem(c, sheet["abilities"]):
                raise bad("class", problem)
    before = resources(sheet)
    slots, pact_n = slot_table(sheet), pact(sheet)[0]
    sheet.setdefault("first", next(iter(levels(sheet))))
    gifts, arcana = skill_gifts(sheet), list(sheet.get("arcana", []))
    sheet["classes"][name] = sheet["classes"].get(name, 0) + 1
    asked: dict[str, Any] = {
        k: answer[k]
        for k in (
            "cantrips",
            "spells",
            "expertise",
            "metamagic",
            "invocations",
            "masteries",
            "style",
            "options",
            "arcana",
        )
        if answer.get(k)
    }
    if "arcana" in asked and name != "warlock":
        raise bad("arcana", "a warlock's level gives those")
    sheet["options"].update(checked_options(sheet, asked.pop("options", {})))
    skills = list(dict.fromkeys(slug(str(s)) for s in answer.get("skills", [])))
    if wrong := [s for s in skills if s not in SKILLS or s in sheet["skills"]]:
        raise bad("skills", f"{', '.join(wrong)}: not a skill you can gain")
    for count, among in [g for g in skill_gifts(sheet) if g not in gifts]:
        gain_skills(sheet, count, among, skills)
    feat = slug(str(answer.get("feat", "")))
    if answer.get("raises") and not feat:
        feat = "ability-score-improvement"
    if feat:
        due = table("classes")[name]["table"][sheet["classes"][name] - 1]["features"]
        if "Ability Score Improvement" not in due and "Epic Boon" not in due:
            raise bad("feat", "this level gives no feat and no ability points")
        if feat not in table("feats"):
            raise bad("feat", f"{feat!r}: not a feat")
        if feat.startswith("boon-") and total_level(sheet) < 19:
            raise bad("feat", "an epic boon needs level 19")
        raises = [str(a) for a in answer.get("raises", [])]
        if len(raises) > 2 or any(a not in ABILITIES for a in raises):
            raise bad("raises", "one or two abilities, by their short names")
        take_feat(
            sheet,
            feat,
            raises * 2
            if len(raises) == 1 and feat == "ability-score-improvement"
            else raises or None,
            skills,
        )
    if skills:
        raise bad("skills", f"{', '.join(skills)}: this level doesn't give you that")
    if name == "fighter" and slug(str(asked.get("style", ""))) not in ("", *sheet["style"]):
        of_class = [s for s in sheet["style"] if s not in sheet["feats"]]
        if len(of_class) >= style_count(sheet):  # the oldest makes way
            sheet["style"].remove(of_class[0])
    _grow(sheet, Spec.model_validate(asked))
    if len([s for s in arcana if s not in sheet.get("arcana", [])]) > 1:
        raise bad("arcana", "a level replaces one arcanum at most")
    if name in ("bard", "sorcerer", "warlock"):
        sheet.setdefault("study", {})[name] = 1
    top = max_hp(sheet)
    sheet["hp"] = min(effective_max({**sheet, "max_hp": top}), sheet["hp"] + top - sheet["max_hp"])
    sheet["max_hp"] = top
    sheet["hit_dice"][name] = sheet["hit_dice"].get(name, 0) + 1
    for key, n in slot_table(sheet).items():
        sheet["slots"][key] = sheet["slots"].get(key, 0) + max(0, n - slots.get(key, 0))
    sheet["pact"] = sheet.get("pact", 0) + max(0, pact(sheet)[0] - pact_n)
    for key, r in resources(sheet).items():
        gained = r["max"] - before.get(key, {"max": 0})["max"]
        sheet["uses"][key] = sheet["uses"].get(key, 0) + max(0, gained)
    return sheet
