"""What each spell does in play, written by hand from its text (SRD 5.2.1).

A spell's prose is too loose to read by pattern the way a stat block's is, so the spells that change
a fight are set down here with a few helpers. `tests/test_spellbook.py` checks every die and flat
number below against the spell's own text. A spell that isn't here is a **story spell**: casting it
spends what it costs and hands the narrator the rule's words, which are its effect.

Scaling (`up`) is per slot level above the spell's own: `dice` onto every op marked `s=True` (the
first damage or heal op when none is), `count` more targets, `attacks` more rays. A cantrip's damage
grows by its own dice at levels 5, 11 and 17.
"""

from __future__ import annotations

from typing import Any

from uro_5e.compile import Act, Op

END_SRC: Op = {"kind": "end", "whose": "source"}
START_SRC: Op = {"kind": "start", "whose": "source"}
END_TGT: Op = {"kind": "end", "whose": "target"}
START_TGT: Op = {"kind": "start", "whose": "target"}
LASTS: Op = {"kind": "duration"}
ELEMENTS = ["acid", "cold", "fire", "lightning", "poison"]


def D(dice: str, type_: str | list[str], **kw: Any) -> Op:
    if isinstance(type_, list):
        return {"op": "damage", "dice": dice, "type": type_[0], "types": type_, **kw}
    return {"op": "damage", "dice": dice, "type": type_, **kw}


def C(name: str, until: Op | None = None, **kw: Any) -> Op:
    return {"op": "condition", "name": name, "until": until or LASTS, **kw}


def M(*mods: Op, until: Op | None = None, **kw: Any) -> Op:
    return {"op": "mod", "mods": list(mods), "until": until or LASTS, **kw}


def H(dice: str, **kw: Any) -> Op:
    return {"op": "heal", "dice": dice, **kw}


def adv(on: str, **kw: Any) -> Op:
    return {"k": "adv", "on": on, **kw}


def dis(on: str, **kw: Any) -> Op:
    return {"k": "dis", "on": on, **kw}


def resist(*types: str) -> list[Op]:
    return [{"k": "resist", "type": t} for t in types]


HALF: Op = {"op": "half"}
W: Op = {"kind": "with_last"}  # ends with the effect before it
EACH: dict[str, Any] = {"save_ends": "each"}
BPS = ("bludgeoning", "piercing", "slashing")

ABILITIES = ("str", "dex", "con", "int", "wis", "cha")
SOAKED = ("bludgeoning", "piercing", "slashing", *ELEMENTS, "necrotic", "radiant", "thunder")

_BOOK: dict[str, dict[str, Any]] = {}


def S(spell_id: str, **fields: Any) -> None:
    _BOOK[spell_id] = fields


def blast(spell_id: str, save: str, ops: list[Op], area: Any = None, **kw: Any) -> None:
    """A save for half against one target or an area."""
    S(spell_id, save=save, fail=ops, success=[HALF], area=area, **kw)


def ray(spell_id: str, ops: list[Op], **kw: Any) -> None:
    S(spell_id, attack=kw.pop("attack", "ranged"), hit=ops, **kw)


def hold(spell_id: str, save: str, ops: list[Op], **kw: Any) -> None:
    """A save or an effect."""
    S(spell_id, save=save, fail=ops, **kw)


def boon(spell_id: str, *ops: Op, **kw: Any) -> None:
    """Something good for the caster's side; no roll."""
    S(spell_id, who=kw.pop("who", "ally"), always=list(ops), **kw)


# --- attack rolls ---
ray(
    "acid-arrow",
    [D("4d4", "acid", s=True), D("2d4", "acid", s=True, later={"edge": "end", "every": False})],
    miss=[D("4d4", "acid", s=True, half=True)],
    up={"dice": "1d4"},
)
ray("chill-touch", [D("1d10", "necrotic"), M({"k": "no_heal"}, until=END_SRC)], attack="melee")
ray("chromatic-orb", [D("3d8", [*ELEMENTS, "thunder"], leap=30)], up={"dice": "1d8"})
ray("eldritch-blast", [D("1d10", "force")], beams=True)
ray("fire-bolt", [D("1d10", "fire")])
ray(
    "guiding-bolt",
    [D("4d6", "radiant"), M({"k": "adv_vs", "once": True}, until=END_SRC)],
    up={"dice": "1d6"},
)
ray("poison-spray", [D("1d12", "poison")])
ray("ray-of-frost", [D("1d8", "cold"), M({"k": "speed", "v": -10}, until=START_SRC)])
ray("ray-of-sickness", [D("2d8", "poison"), C("poisoned", END_SRC)], up={"dice": "1d8"})
ray("scorching-ray", [D("2d6", "fire")], attacks=3, up={"attacks": 1})
ray(
    "shocking-grasp",
    [D("1d8", "lightning"), M({"k": "no_opportunity"}, until=START_TGT)],
    attack="melee",
)
ray("sorcerous-burst", [D("1d8", [*ELEMENTS, "psychic", "thunder"], explode=True)])
ray("starry-wisp", [D("1d8", "radiant"), M({"k": "no_invisible"}, until=END_SRC)])
ray(
    "ice-knife",
    [D("1d10", "piercing")],
    burst={"save": "dex", "size": 5, "fail": [D("2d6", "cold", s=True)]},
    up={"dice": "1d6"},
)
ray(
    "vampiric-touch",
    [D("3d6", "necrotic", drain=0.5)],
    attack="melee",
    again="action",
    up={"dice": "1d6"},
)
ray(
    "flame-blade",
    [D("3d6", "fire", mod=True)],
    attack="melee",
    again="action",
    first=False,
    up={"dice": "1d6"},
)
ray("produce-flame", [D("1d8", "fire")], range=60, again="action", first=False)
ray(
    "spiritual-weapon",
    [D("1d8", "force", mod=True)],
    attack="melee",
    reach=65,
    again="bonus",
    step=20,
    up={"dice": "1d8"},
)
ray(
    "arcane-sword",
    [D("4d12", "force", mod=True)],
    attack="melee",
    reach=95,
    again="bonus",
    step=30,
)
ray(
    "arcane-hand",
    [D("5d8", "force")],
    attack="melee",
    reach=125,
    again="bonus",
    step=60,
    up={"dice": "2d8"},
)
ray(
    "conjure-fey",
    [D("3d12", "psychic", mod=True), C("frightened", START_SRC)],
    attack="melee",
    reach=65,
    again="bonus",
    step=30,
    up={"dice": "1d12"},
)

# --- no roll at all ---
S("magic-missile", who="enemy", always=[D("1d4+1", "force")], attacks=3, up={"attacks": 1})
S(
    "power-word-kill",
    who="enemy",
    always=[{"op": "kill", "max_hp": 100, "else": [D("12d12", "psychic")]}],
)
S(
    "power-word-stun",
    who="enemy",
    always=[
        {
            "op": "if_hp",
            "max": 150,
            "then": [C("stunned", save_ends="each", save="con")],
            "else": [M({"k": "speed_mult", "v": 0}, until=START_SRC)],
        }
    ],
)
S("maze", who="enemy", always=[C("banished", escape_check={"skill": "investigation", "dc": 20})])
S(
    "heat-metal",
    who="enemy",
    save="con",
    always=[D("2d8", "fire")],
    fail=[M(dis("attack"), dis("check"), until=START_SRC)],
    again="bonus",
    same=True,
    up={"dice": "1d8"},
)

# --- a save against one or a few ---
hold(
    "animal-friendship",
    "wis",
    [C("charmed", breaks_on_damage=True)],
    kinds=["beast"],
    up={"count": 1},
)
hold(
    "bane",
    "cha",
    [M({"k": "attack", "dice": "-1d4"}, {"k": "save", "dice": "-1d4"})],
    count=3,
    up={"count": 1},
)
hold("banishment", "cha", [C("banished")], up={"count": 1})
blast("befuddlement", "int", [D("10d12", "psychic"), M({"k": "no_magic"}, until={"kind": "long"})])
hold(
    "bestow-curse",
    "wis",
    [
        C("cursed"),
        {
            "op": "mod",
            "until": W,
            "mods": [],
            "pick": {
                "harm": [{"k": "extra_from_source", "dice": "1d8", "type": "necrotic"}],
                "aim": [{"k": "dis_against_source"}],
                **{
                    a: [dis(f"check:{a}"), dis(f"save:{a}")]
                    for a in ("str", "dex", "con", "int", "wis", "cha")
                },
            },
        },
    ],
)
blast("blight", "con", [D("8d8", "necrotic")], up={"dice": "1d8"}, auto_fail=["plant"])
hold("blindness-deafness", "con", [C("blinded", **EACH)], up={"count": 1})
blast("chain-lightning", "dex", [D("10d8", "lightning")], count=4, up={"count": 1})
hold(
    "charm-monster",
    "wis",
    [C("charmed", breaks_on_damage=True)],
    fighting_adv=True,
    up={"count": 1},
)
hold(
    "charm-person",
    "wis",
    [C("charmed", breaks_on_damage=True)],
    fighting_adv=True,
    kinds=["humanoid"],
    up={"count": 1},
)
hold("command", "wis", [M({"k": "lose_turn"}, until=END_TGT)], up={"count": 1})
hold("compulsion", "wis", [C("charmed", **EACH)], count=6)
hold(
    "contagion",
    "con",
    [D("11d8", "necrotic"), C("poisoned", save_ends="three"), M(dis("save:con"), until=W)],
)
hold("disintegrate", "dex", [D("10d6+40", "force", dust=True)], up={"dice": "3d6"})
blast("dissonant-whispers", "wis", [D("3d6", "psychic"), {"op": "flee"}], up={"dice": "1d6"})
hold("divine-word", "cha", [{"op": "divine_word"}], count=8, range=30)
for _name, _kind in (("beast", ["beast"]), ("person", ["humanoid"]), ("monster", [])):
    hold(
        f"dominate-{_name}",
        "wis",
        [C("charmed", dominated=True, save_on_damage=True)],
        kinds=_kind,
        fighting_adv=True,
    )
hold("enthrall", "wis", [M({"k": "check", "v": -10, "on": "perception"})], count=6)
hold("eyebite", "wis", [C("unconscious", breaks_on_damage=True)], range=60, again="action")
blast("finger-of-death", "con", [D("7d8+30", "necrotic", rises="zombie")])
S(
    "flesh-to-stone",
    save="con",
    fail=[C("restrained", save_ends="three", then=[C("petrified")])],
    success=[M({"k": "speed_mult", "v": 0}, until=START_SRC)],
    auto_ok=["construct"],
)
blast("harm", "con", [D("14d6", "necrotic"), {"op": "max_hp_loss", "half_ok": False}])
blast("hellish-rebuke", "dex", [D("2d10", "fire")], up={"dice": "1d10"})
hold(
    "hideous-laughter",
    "wis",
    [C("prone", {}), C("incapacitated", save_on_damage=True, **EACH)],
    up={"count": 1},
)
hold("hold-monster", "wis", [C("paralyzed", **EACH)], up={"count": 1})
hold("hold-person", "wis", [C("paralyzed", **EACH)], kinds=["humanoid"], up={"count": 1})
blast("inflict-wounds", "con", [D("2d10", "necrotic")], up={"dice": "1d10"})
hold(
    "irresistible-dance",
    "wis",
    [
        C("charmed", **EACH),
        M(dis("save:dex"), dis("attack"), {"k": "adv_vs"}, {"k": "speed_mult", "v": 0}, until=W),
    ],
    success=[M({"k": "speed_mult", "v": 0}, until=END_TGT)],
)
hold("levitate", "con", [M({"k": "speed_mult", "v": 0})])
hold(
    "mass-suggestion",
    "wis",
    [C("charmed", breaks_on_damage=True), M({"k": "indifferent"}, until=W)],
    count=12,
)
blast("mind-spike", "wis", [D("3d8", "psychic"), M({"k": "no_invisible"})], up={"dice": "1d8"})
hold(
    "phantasmal-force",
    "int",
    [M({"k": "tick", "dice": "2d8", "type": "psychic", "edge": "start", "whose": "source"})],
)
blast(
    "phantasmal-killer",
    "wis",
    [
        D("4d10", "psychic", s=True),
        M(
            dis("check"),
            dis("attack"),
            {"k": "tick", "dice": "4d10", "type": "psychic", "edge": "end", "save": "wis"},
        ),
    ],
    up={"dice": "1d10"},
)
hold("polymorph", "wis", [{"op": "polymorph"}], who="any", willing=True)
hold("true-polymorph", "wis", [{"op": "polymorph", "any": True}], who="any", willing=True)
hold(
    "enlarge-reduce",
    "con",
    [
        M(
            hostile="reduce",
            pick={
                "enlarge": [
                    adv("check:str"),
                    adv("save:str"),
                    {"k": "size", "v": 1},
                    {"k": "extra", "dice": "1d4", "type": "same", "when": "weapon"},
                ],
                "reduce": [
                    dis("check:str"),
                    dis("save:str"),
                    {"k": "size", "v": -1},
                    {"k": "damage", "dice": "-1d4", "when": "weapon"},
                ],
            },
        )
    ],
    who="any",
    willing=True,
)
S("plant-growth", area=("sphere", 100), who="any", zone={"thick": 4, "rounds": 14400})
hold(
    "ray-of-enfeeblement",
    "con",
    [
        M(
            dis("attack:str"),
            dis("check:str"),
            dis("save:str"),
            {"k": "damage", "dice": "-1d8"},
            **EACH,
        )
    ],
    success=[M(dis("attack", once=True), until=START_SRC)],
)
hold("resilient-sphere", "dex", [C("banished", in_place=True)])
hold("sacred-flame", "dex", [D("1d8", "radiant")], no_cover=True)
hold("suggestion", "wis", [C("charmed", breaks_on_damage=True), M({"k": "indifferent"}, until=W)])
hold(
    "telekinesis",
    "str",
    [C("restrained", END_SRC), {"op": "move", "way": "any", "feet": 30}],
    again="action",
)
hold("vicious-mockery", "wis", [D("1d6", "psychic"), M(dis("attack", once=True), until=END_TGT)])
hold(
    "ensnaring-strike",
    "str",
    [
        C("restrained", escape_check={"skill": "athletics"}),
        M({"k": "tick", "dice": "1d6", "type": "piercing", "edge": "start"}, until=W),
    ],
    on_hit=True,
    up={"dice": "1d6"},
)

# --- a save in an area, once ---
hold("acid-splash", "dex", [D("1d6", "acid")], area=("sphere", 5))
blast("burning-hands", "dex", [D("3d6", "fire")], ("cone", 15), up={"dice": "1d6"})
hold(
    "calm-emotions",
    "cha",
    [M({"k": "indifferent"}, breaks_on_damage=True)],
    area=("sphere", 20),
    kinds=["humanoid"],
)
blast("circle-of-death", "con", [D("8d8", "necrotic")], ("sphere", 60), up={"dice": "2d8"})
hold("color-spray", "con", [C("blinded", END_SRC)], area=("cone", 15))
blast("cone-of-cold", "con", [D("8d8", "cold")], ("cone", 60), up={"dice": "1d8"})
hold(
    "confusion",
    "wis",
    [M({"k": "confused"}, {"k": "no_reactions"}, **EACH)],
    area=("sphere", 10),
    up={"size": 5},
)
S(
    "delayed-blast-fireball",
    save="dex",
    area=("sphere", 20),
    fail=[D("12d6", "fire")],
    success=[HALF],
    fuse="1d6",
    up={"dice": "1d6"},
)
hold("faerie-fire", "dex", [M({"k": "adv_vs"}, {"k": "no_invisible"})], area=("cube", 20))
hold("fear", "wis", [C("frightened", flees=True, unseen=True, **EACH)], area=("cone", 30))
blast("fireball", "dex", [D("8d6", "fire")], ("sphere", 20), up={"dice": "1d6"})
blast("fire-storm", "dex", [D("7d10", "fire")], ("cube", 30))
blast(
    "flame-strike",
    "dex",
    [D("5d6", "fire", s=True), D("5d6", "radiant", s=True)],
    ("cylinder", 10),
    up={"dice": "1d6"},
)
blast("freezing-sphere", "con", [D("10d6", "cold")], ("sphere", 60), up={"dice": "1d6"})
hold(
    "hypnotic-pattern",
    "wis",
    [
        C("charmed", breaks_on_damage=True),
        C("incapacitated", W),
        M({"k": "speed_mult", "v": 0}, until=W),
    ],
    area=("cube", 30),
)
blast(
    "ice-storm",
    "dex",
    [D("2d10", "bludgeoning", s=True), D("4d6", "cold")],
    ("cylinder", 20),
    up={"dice": "1d10"},
    zone={"difficult": True, "rounds": 1},
)
blast("lightning-bolt", "dex", [D("8d6", "lightning")], ("line", 100, 5), up={"dice": "1d6"})
blast(
    "meteor-swarm", "dex", [D("20d6", "fire"), D("20d6", "bludgeoning")], ("sphere", 40), points=4
)
S("prismatic-spray", save="dex", area=("cone", 60), fail=[{"op": "prismatic"}],
  success=[{"op": "prismatic", "half": True}])  # fmt: skip
blast(
    "shatter",
    "con",
    [D("3d8", "thunder")],
    ("sphere", 10),
    up={"dice": "1d8"},
    dis_kinds=["construct"],
)
hold(
    "sleep",
    "wis",
    [
        C(
            "incapacitated",
            save_ends="next",
            then=[C("unconscious", breaks_on_damage=True)],
            breaks_on_damage=True,
        )
    ],
    area=("sphere", 5),
    who="enemy",
)
hold(
    "slow",
    "wis",
    [
        M(
            {"k": "speed_mult", "v": 0.5},
            {"k": "ac", "v": -2},
            {"k": "save", "v": -2, "on": "dex"},
            {"k": "no_reactions"},
            {"k": "one_act"},
            {"k": "one_attack"},
            **EACH,
        )
    ],
    area=("cube", 40),
    who="enemy",
    count=6,
)
S(
    "sunbeam",
    save="con",
    area=("line", 60, 5),
    fail=[D("6d8", "radiant"), C("blinded", START_SRC)],
    success=[HALF],
    again="action",
)
blast(
    "sunburst",
    "con",
    [D("12d6", "radiant"), C("blinded", {"kind": "rounds", "rounds": 10}, **EACH)],
    ("sphere", 60),
)
blast(
    "thunderwave",
    "con",
    [D("2d8", "thunder"), {"op": "move", "way": "push", "feet": 10}],
    ("cube", 15),
    up={"dice": "1d8"},
)
blast(
    "vitriolic-sphere",
    "dex",
    [D("10d4", "acid", s=True), D("5d4", "acid", later={"edge": "end", "every": False})],
    ("sphere", 20),
    up={"dice": "2d4"},
)
blast(
    "weird",
    "wis",
    [
        D("10d10", "psychic"),
        M({"k": "tick", "dice": "5d10", "type": "psychic", "edge": "end", "save": "wis"}),
        C("frightened", W),
    ],
    ("sphere", 30),
    who="enemy",
)
S(
    "call-lightning",
    save="dex",
    area=("sphere", 5),
    fail=[D("3d10", "lightning")],
    success=[HALF],
    again="action",
    up={"dice": "1d10"},
)

# --- ground that stays (zones): who enters, ends or starts a turn there makes the spell's save ---
S(
    "black-tentacles",
    save="str",
    area=("cube", 20),
    who="any",
    fail=[D("3d6", "bludgeoning"), C("restrained", escape_check={"skill": "athletics"})],
    zone={"difficult": True, "on": ["cast", "enter", "end"]},
)
S(
    "blade-barrier",
    save="dex",
    area=("line", 100, 5),
    who="any",
    fail=[D("6d10", "force")],
    success=[HALF],
    zone={"difficult": True, "on": ["cast", "enter", "end"], "cover": 5},
)
S(
    "cloudkill",
    save="con",
    area=("sphere", 20),
    who="any",
    fail=[D("5d8", "poison")],
    success=[HALF],
    zone={"obscured": True, "on": ["cast", "enter", "end"], "drift": 10},
    up={"dice": "1d8"},
)
S(
    "conjure-animals",
    save="dex",
    area=("sphere", 10),
    who="enemy",
    fail=[D("3d10", "slashing")],
    zone={"on": ["enter", "end"], "move": 30, "move_cost": "free"},
    up={"dice": "1d10"},
)
S(
    "conjure-celestial",
    save="dex",
    area=("cylinder", 10),
    who="enemy",
    fail=[D("6d12", "radiant")],
    success=[HALF],
    zone={
        "on": ["cast", "enter", "end"],
        "move": 30,
        "move_cost": "free",
        "allies": [H("4d12", mod=True)],
    },
    up={"dice": "1d12"},
)
S(
    "conjure-elemental",
    save="dex",
    area=("sphere", 5),
    who="enemy",
    fail=[D("8d8", ["lightning", "thunder", "fire", "cold"]), C("restrained", save_ends="each")],
    zone={"on": ["enter", "start"], "one": True},
    up={"dice": "1d8"},
)
S(
    "conjure-minor-elementals",
    self=True,
    area=("emanation", 15),
    who="enemy",
    zone={
        "follow": True,
        "difficult": True,
        "difficult_for": "enemy",
        "extra": {"dice": "2d8", "type": "fire", "choice": ["fire", "acid", "cold", "lightning"]},
    },
    up={"dice": "1d8"},
)
S(
    "conjure-woodland-beings",
    self=True,
    save="wis",
    area=("emanation", 10),
    who="enemy",
    fail=[D("5d8", "force")],
    success=[HALF],
    zone={"follow": True, "on": ["enter", "end"]},
    up={"dice": "1d8"},
)
S("darkness", area=("sphere", 15), who="any", zone={"obscured": True, "magic_dark": True})
S("daylight", area=("sphere", 60), who="any", zone={"light": True})
S(
    "earthquake",
    save="dex",
    area=("sphere", 100),
    who="any",
    fail=[C("prone", {}), {"op": "break_conc"}],
    zone={"difficult": True, "on": ["cast", "tick"]},
)
S(
    "entangle",
    save="str",
    area=("cube", 20),
    who="any",
    fail=[C("restrained", escape_check={"skill": "athletics"})],
    zone={"difficult": True, "on": ["cast"]},
)
S(
    "faithful-hound",
    save="dex",
    area=("sphere", 5),
    who="enemy",
    fail=[D("4d8", "force")],
    zone={"on": ["tick"], "one": True},
)
S(
    "flaming-sphere",
    save="dex",
    area=("sphere", 5),
    who="any",
    fail=[D("2d6", "fire")],
    success=[HALF],
    zone={"on": ["end"], "move": 30, "ram": True},
    up={"dice": "1d6"},
)
S("fog-cloud", area=("sphere", 20), who="any", zone={"obscured": True}, up={"size": 20})
S(
    "grease",
    save="dex",
    area=("cube", 10),
    who="any",
    fail=[C("prone", {})],
    zone={"difficult": True, "on": ["cast", "enter", "end"]},
)
S(
    "guardian-of-faith",
    save="dex",
    area=("sphere", 10),
    who="enemy",
    fail=[D("20", "radiant")],
    success=[HALF],
    zone={"on": ["enter", "start"], "pool": 60},
)
S(
    "gust-of-wind",
    self=True,
    save="str",
    area=("line", 60, 10),
    who="any",
    fail=[{"op": "move", "way": "push", "feet": 15}],
    zone={"on": ["cast", "end"]},
)
S(
    "incendiary-cloud",
    save="dex",
    area=("sphere", 20),
    who="any",
    fail=[D("10d8", "fire")],
    success=[HALF],
    zone={"obscured": True, "on": ["cast", "enter", "end"], "drift": 10},
)
S(
    "insect-plague",
    save="con",
    area=("sphere", 20),
    who="any",
    fail=[D("4d10", "piercing")],
    success=[HALF],
    zone={"difficult": True, "on": ["cast", "enter", "end"]},
    up={"dice": "1d10"},
)
S(
    "moonbeam",
    save="con",
    area=("cylinder", 5),
    who="any",
    fail=[D("2d10", "radiant")],
    success=[HALF],
    zone={"on": ["cast", "enter", "end"], "move": 60, "move_cost": "action"},
    up={"dice": "1d10"},
)
S(
    "reverse-gravity",
    save="dex",
    area=("cylinder", 50),
    who="any",
    fail=[D("10d6", "bludgeoning", rule="falling"), C("prone", {})],
    zone={"on": ["cast"]},
)
S("silence", area=("sphere", 20), who="any",
  zone={"silent": True, "mods_all": [{"k": "immune", "type": "thunder"}]})  # fmt: skip
S(
    "sleet-storm",
    save="dex",
    area=("cylinder", 20),
    who="any",
    fail=[C("prone", {}), {"op": "break_conc"}],
    zone={"difficult": True, "obscured": True, "on": ["enter", "start"]},
)
S(
    "spike-growth",
    area=("sphere", 20),
    who="any",
    zone={"difficult": True, "per_step": {"dice": "2d4", "type": "piercing"}},
)
S(
    "spirit-guardians",
    self=True,
    save="wis",
    area=("emanation", 15),
    who="enemy",
    fail=[D("3d8", ["radiant", "necrotic"])],
    success=[HALF],
    zone={"follow": True, "on": ["enter", "end"], "slow": True},
    up={"dice": "1d8"},
)
S(
    "stinking-cloud",
    save="con",
    area=("sphere", 20),
    who="any",
    fail=[C("poisoned", {"kind": "turn"}), M({"k": "lose_acts"}, until=W)],
    zone={"obscured": True, "on": ["start"]},
)
S(
    "storm-of-vengeance",
    save="con",
    area=("sphere", 300),
    who="any",
    fail=[D("2d6", "thunder"), C("deafened")],
    zone={
        "on": ["cast"],
        "script": [
            [],
            [D("4d6", "acid")],
            [D("10d6", "lightning")],
            [D("2d6", "bludgeoning")],
            [D("1d6", "cold")],
        ],
    },
)
S(
    "tsunami",
    save="str",
    area=("line", 300, 50),
    who="any",
    fail=[D("6d10", "bludgeoning")],
    success=[HALF],
    zone={"on": ["cast"], "drift": 50},
)
S(
    "wall-of-fire",
    save="dex",
    area=("line", 60, 5),
    who="any",
    fail=[D("5d8", "fire")],
    success=[HALF],
    zone={"opaque": True, "on": ["cast", "enter", "end"], "margin": 10, "no_save_after": True},
    up={"dice": "1d8"},
)
S("wall-of-force", area=("line", 100, 5), who="any", zone={"solid": True})
S(
    "wall-of-ice",
    save="dex",
    area=("line", 100, 5),
    who="any",
    fail=[D("10d6", "cold")],
    success=[HALF],
    zone={"solid": True, "opaque": True, "on": ["cast"]},
    up={"dice": "2d6"},
)
S("wall-of-stone", area=("line", 100, 5), who="any", zone={"solid": True, "opaque": True})
S(
    "wall-of-thorns",
    save="dex",
    area=("line", 60, 5),
    who="any",
    fail=[D("7d8", "piercing")],
    success=[HALF],
    zone={"opaque": True, "on": ["cast", "enter", "end"], "thick": 4},
    up={"dice": "1d8"},
)
S(
    "web",
    save="dex",
    area=("cube", 20),
    who="any",
    fail=[C("restrained", escape_check={"skill": "athletics"})],
    zone={"difficult": True, "on": ["enter", "start"], "within": True},
)
S(
    "wind-wall",
    save="str",
    area=("line", 50, 5),
    who="any",
    fail=[D("4d8", "bludgeoning")],
    success=[HALF],
    zone={"on": ["cast"]},
)
S("forcecage", area=("cube", 20), who="any", zone={"cage": True})
S(
    "antilife-shell",
    self=True,
    area=("emanation", 10),
    who="enemy",
    zone={"follow": True, "bars": ["construct", "undead"]},
)
S(
    "antimagic-field",
    self=True,
    area=("emanation", 10),
    who="any",
    zone={"follow": True, "antimagic": True},
)
S("globe-of-invulnerability", self=True, area=("emanation", 10), who="any", zone={"globe": 5})
S("magic-circle", area=("cylinder", 10), who="any", zone={"ward": True})

# --- healing ---
boon("cure-wounds", H("2d8", mod=True), up={"dice": "2d8"}, count=1)
boon("healing-word", H("2d4", mod=True), up={"dice": "2d4"}, count=1)
boon("mass-cure-wounds", H("5d8", mod=True), up={"dice": "1d8"}, count=6)
boon("mass-healing-word", H("2d4", mod=True), up={"dice": "1d4"}, count=6)
boon(
    "mass-heal",
    {"op": "heal_pool", "n": 700},
    {"op": "cure", "names": ["blinded", "deafened", "poisoned"]},
    count=20,
)
boon(
    "heal",
    H("70"),
    {"op": "cure", "names": ["blinded", "deafened", "poisoned"]},
    up={"dice": "10"},
    count=1,
)
boon(
    "power-word-heal",
    {"op": "heal_full"},
    {"op": "cure", "names": ["charmed", "frightened", "paralyzed", "poisoned", "stunned", "prone"]},
    count=1,
)
boon("prayer-of-healing", H("2d8"), {"op": "short_rest"}, up={"dice": "1d8"}, count=5)
boon("regenerate", H("4d8+15"), M({"k": "regen", "v": 1}), count=1)
boon("revivify", {"op": "revive", "hp": 1}, count=1)
boon("spare-the-dying", {"op": "stabilize"}, count=1)
boon(
    "lesser-restoration",
    {"op": "cure_one", "names": ["paralyzed", "blinded", "poisoned", "deafened"]},
    count=1,
)
boon("greater-restoration", {"op": "restore"}, count=1)
boon("remove-curse", {"op": "cure", "names": ["cursed"]}, count=1)
boon("aid", {"op": "max_hp", "v": 5}, up={"v": 5}, count=3)
boon("false-life", {"op": "temp", "dice": "2d4+4"}, up={"dice": "5"}, self=True)
boon(
    "heroes-feast",
    {"op": "max_hp", "dice": "2d10"},
    M(
        *resist("poison"),
        {"k": "condition_immune", "name": "frightened"},
        {"k": "condition_immune", "name": "poisoned"},
        until={"kind": "rounds", "rounds": 14400},
    ),
    count=12,
)

# --- boons ---
boon("animal-shapes", {"op": "polymorph", "max_cr": 4}, count=6)
boon(
    "aura-of-life",
    self=True,
    area=("emanation", 30),
    zone={"follow": True, "mods": resist("necrotic"), "raise": 1},
)
boon("alter-self", M({"k": "natural_weapons", "dice": "1d6"}), self=True)
boon("barkskin", M({"k": "ac_min", "v": 17}), count=1)
boon("beacon-of-hope", M(adv("save:wis"), adv("death"), {"k": "heal_max"}), count=8)
boon(
    "bless",
    M({"k": "attack", "dice": "1d4"}, {"k": "save", "dice": "1d4"}),
    count=3,
    up={"count": 1},
)
boon("blink", M({"k": "blink"}), self=True)
boon("blur", M({"k": "dis_vs"}), self=True)
boon("darkvision", M({"k": "sense", "name": "darkvision", "v": 150}), count=1)
boon("death-ward", M({"k": "death_ward"}), count=1)
boon(
    "dispel-evil-and-good",
    M({"k": "dis_vs", "kinds": ["celestial", "elemental", "fey", "fiend", "undead"]}),
    self=True,
)
boon(
    "divine-favor", M({"k": "extra", "dice": "1d4", "type": "radiant", "when": "weapon"}), self=True
)
boon(
    "dragons-breath",
    M({"k": "breath", "dice": "3d6", "types": ELEMENTS}),
    count=1,
    up={"dice": "1d6"},
)
boon("enhance-ability", M(adv("check", choice=ABILITIES, by="on")), count=1, up={"count": 1})
boon("etherealness", M({"k": "ethereal"}), self=True)
boon(
    "expeditious-retreat",
    M({"k": "bonus_dash"}),
    {"op": "take", "actions": ["dash"], "all": True},
    self=True,
)
boon("feather-fall", M({"k": "no_fall"}), count=5)
boon(
    "fire-shield",
    M(
        pick={
            "warm": [*resist("cold"), {"k": "thorns", "dice": "2d8", "type": "fire"}],
            "chill": [*resist("fire"), {"k": "thorns", "dice": "2d8", "type": "cold"}],
        }
    ),
    self=True,
)
boon("fly", M({"k": "fly", "v": 60}), count=1, up={"count": 1})
boon("foresight", M(adv("attack"), adv("check"), adv("save"), {"k": "dis_vs"}), count=1)
boon(
    "freedom-of-movement",
    M(
        {"k": "free_move"},
        {"k": "condition_immune", "name": "paralyzed"},
        {"k": "condition_immune", "name": "restrained"},
    ),
    count=1,
    up={"count": 1},
)
boon("glibness", M({"k": "check_floor", "v": 15, "on": "cha"}), self=True)
boon("greater-invisibility", C("invisible"), count=1)
boon("invisibility", C("invisible", breaks_on_act=True), count=1, up={"count": 1})
boon("guidance", M({"k": "check", "dice": "1d4", "choice": "skill", "by": "on"}), count=1)
boon(
    "haste",
    M({"k": "speed_mult", "v": 2}, {"k": "ac", "v": 2}, adv("save:dex"), {"k": "haste"}),
    count=1,
)
boon(
    "heroism",
    M({"k": "condition_immune", "name": "frightened"}, {"k": "temp_each_turn"}),
    count=1,
    up={"count": 1},
)
boon(
    "holy-aura",
    self=True,
    area=("emanation", 30),
    zone={"follow": True, "mods": [adv("save"), {"k": "dis_vs"}]},
)
boon("jump", M({"k": "jump", "v": 30}), count=1, up={"count": 1})
boon("longstrider", M({"k": "speed", "v": 10}), count=1, up={"count": 1})
boon("mage-armor", M({"k": "ac_base", "v": 13}), count=1)
boon(
    "magic-weapon",
    M({"k": "attack", "v": 1, "when": "weapon"}, {"k": "damage", "v": 1, "when": "weapon"}),
    count=1,
)
boon(
    "mind-blank",
    M({"k": "immune", "type": "psychic"}, {"k": "condition_immune", "name": "charmed"}),
    count=1,
)
boon("mirror-image", M({"k": "images", "v": 3}), self=True)
boon("pass-without-trace", M({"k": "check", "v": 10, "on": "stealth"}), count=8, range=30)
boon(
    "protection-from-energy",
    M({"k": "resist", "type": "fire", "choice": ["acid", "cold", "fire", "lightning", "thunder"]}),
    count=1,
)
boon(
    "protection-from-evil-and-good",
    M({"k": "dis_vs", "kinds": ["aberration", "celestial", "elemental", "fey", "fiend", "undead"]}),
    count=1,
)
boon(
    "protection-from-poison",
    {"op": "cure", "names": ["poisoned"]},
    M(*resist("poison"), adv("save_vs:poisoned")),
    count=1,
)
boon("resistance", M({"k": "soak", "dice": "1d4", "choice": SOAKED}), count=1)
boon("sanctuary", M({"k": "sanctuary"}, breaks_on_act=True), count=1)
boon("see-invisibility", M({"k": "see_invisible"}), self=True)
boon("shield", M({"k": "ac", "v": 5}, until=START_SRC), self=True)
boon("shield-of-faith", M({"k": "ac", "v": 2}), count=1)
boon("shillelagh", M({"k": "shillelagh"}), self=True)
boon("spider-climb", M({"k": "climb"}), count=1, up={"count": 1})
boon("stoneskin", M(*resist(*BPS)), count=1)
boon(
    "true-seeing", M({"k": "see_invisible"}, {"k": "sense", "name": "truesight", "v": 120}), count=1
)
boon(
    "warding-bond",
    M({"k": "ac", "v": 1}, {"k": "save", "v": 1}, {"k": "resist", "type": "all"}, {"k": "bond"}),
    count=1,
)
boon("shapechange", {"op": "polymorph", "own_level": True, "keeps": True, "any": True}, self=True)
boon("goodberry", {"op": "goodberry", "n": 10}, self=True)
boon("mislead", C("invisible", breaks_on_act=True), self=True)
boon(
    "gaseous-form",
    M(
        *resist(*BPS),
        {"k": "condition_immune", "name": "prone"},
        adv("save:str"),
        adv("save:dex"),
        adv("save:con"),
        {"k": "lose_acts"},
        {"k": "speed_is", "v": 10},
    ),
    count=1,
    up={"count": 1},
)
boon("time-stop", {"op": "extra_turns", "dice": "1d4+1"}, self=True)

# --- getting about, undoing, answering ---
boon("misty-step", {"op": "teleport", "feet": 30}, self=True)
boon("dimension-door", {"op": "teleport", "feet": 500}, self=True)
S("dispel-magic", who="any", always=[{"op": "dispel"}])
S("counterspell", who="enemy", save="con", fail=[{"op": "counter"}])

# --- marks and smites: a rider on the caster's own hits ---
S("hex", who="enemy", always=[M({"k": "marked", "dice": "1d6", "type": "necrotic"},
                                     dis("check:str", choice=ABILITIES, by="on"))])  # fmt: skip
S("hunters-mark", who="enemy", always=[M({"k": "marked", "dice": "1d6", "type": "force"})])
S(
    "divine-smite",
    on_hit=True,
    always=[D("2d8", "radiant", plus={"kinds": ["fiend", "undead"], "dice": "1d8"})],
    up={"dice": "1d8"},
)
S(
    "searing-smite",
    on_hit=True,
    always=[
        D("1d6", "fire", s=True),
        M({"k": "tick", "dice": "1d6", "type": "fire", "edge": "start", "save": "con"}),
    ],
    up={"dice": "1d6"},
)
S(
    "shining-smite",
    on_hit=True,
    always=[D("2d6", "radiant"), M({"k": "adv_vs"}, {"k": "no_invisible"})],
    up={"dice": "1d6"},
)
S("true-strike", self=True, who="enemy", weapon=True, always=[])

# --- creatures ---
S("animate-objects", self=True, summon={"stat": "animated-object", "per_mod": True})
S("find-steed", self=True, summon={"stat": "otherworldly-steed", "lasting": True})
S("find-familiar", self=True, summon={"stat": "owl", "lasting": True, "passive": True})
S("giant-insect", self=True, summon={"stat": "giant-insect"})
S("summon-dragon", self=True, summon={"stat": "draconic-spirit"})
S("animate-dead", self=True, summon={"stat": "skeleton", "lasting": True}, up={"count": 2})
S("create-undead", self=True, summon={"stat": "ghoul", "count": 3, "lasting": True})


def authored() -> dict[str, dict[str, Any]]:
    return _BOOK


def refine(act: Act) -> Act:
    """The compiled act with what's authored here in place of what was read from prose."""
    fields = _BOOK.get(act.id)
    if fields is None:
        # a story spell: nothing in the numbers changes, its words are what happens
        return act.model_copy(
            update={
                "attack": None, "save": None, "zone": None, "hit": [], "miss": [], "fail": [],
                "success": [], "always": [{"op": "story", "text": act.text}], "scale": {},
            }
        )  # fmt: skip
    known = ("attack", "save", "area", "zone", "hit", "miss", "fail", "success", "always", "up",
             "attacks", "count", "who", "range", "reach", "self")  # fmt: skip
    target: dict[str, Any] = {
        "range": fields.get("range", act.target.get("range", 0)),
        "who": fields.get("who", "enemy"),
    }
    if fields.get("self"):
        target["self"] = True
    elif not fields.get("area"):
        target["count"] = fields.get("count", 1)
    if area := fields.get("area"):
        target["area"] = {"shape": area[0], "size": area[1]}
        if len(area) > 2:
            target["area"]["width"] = area[2]
        if fields.get("count"):
            target["count"] = fields["count"]
        if act.target.get("self"):
            target["origin"] = "self"
    attack = None
    if fields.get("attack"):
        reach = fields.get("reach", 5)
        attack = {
            "kind": fields["attack"],
            "reach": reach,
            "range": target["range"] if fields["attack"] == "ranged" else 0,
            "long": target["range"] if fields["attack"] == "ranged" else 0,
        }
        if fields["attack"] == "melee":
            target["range"] = reach
    extra = {k: v for k, v in fields.items() if k not in known}
    return act.model_copy(
        update={
            "attack": attack,
            "save": {"ability": fields["save"], "dc": None} if fields.get("save") else None,
            "target": {**target, **extra},
            "zone": fields.get("zone"),
            "attacks": fields.get("attacks", 1),
            "scale": fields.get("up", {}),
            **{k: fields.get(k, []) for k in ("hit", "miss", "fail", "success", "always")},
        }
    )
