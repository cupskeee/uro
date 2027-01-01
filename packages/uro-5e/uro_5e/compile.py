"""Rule text into effects the fight can play.

The 2024 rules are written in a small, regular language ("Melee Attack Roll: +9, reach 15 ft. Hit:
12 (2d6 + 5) Bludgeoning damage"). This reads it, for a monster's action and for a spell alike,
into one shape, an `Act`:

    who it reaches (`target`), what is rolled (`attack` or `save`), and lists of ops for each way
    it can go: `hit`, `miss`, `fail`, `success`, `always`.

An op is a dict with an `op` key: damage, heal, temp, condition, move, mod, note. **Nothing is
dropped**: a sentence that isn't wholly read into ops is kept as a `note` op holding the rule's own
words, which goes to the narrator with the turn. `coverage()` counts them.
"""

from __future__ import annotations

import json
import re
from functools import cache
from typing import Any

from pydantic import BaseModel, Field

Op = dict[str, Any]

ABILITY = {
    "strength": "str", "dexterity": "dex", "constitution": "con",
    "intelligence": "int", "wisdom": "wis", "charisma": "cha",
}  # fmt: skip
DAMAGE = (
    "Acid|Bludgeoning|Cold|Fire|Force|Lightning|Necrotic|Piercing|Poison|Psychic|Radiant|"
    "Slashing|Thunder"
)
CONDITIONS = (
    "Blinded|Charmed|Deafened|Frightened|Grappled|Incapacitated|Invisible|Paralyzed|Petrified|"
    "Poisoned|Prone|Restrained|Stunned|Unconscious"
)
SIZES = ("tiny", "small", "medium", "large", "huge", "gargantuan")
NUMBERS = {
    "one": 1, "two": 2, "three": 3, "four": 4, "five": 5, "six": 6, "seven": 7, "eight": 8,
    "nine": 9, "ten": 10, "twelve": 12, "a": 1, "an": 1,
}  # fmt: skip
_AB = "Strength|Dexterity|Constitution|Intelligence|Wisdom|Charisma"


class Act(BaseModel):
    """One thing a creature can do, read from its text."""

    id: str
    name: str
    cost: str = "action"  # action | bonus | reaction | legendary | free
    text: str = ""
    attack: dict[str, Any] | None = None  # {kind: melee|ranged|both, bonus?, reach, range, long}
    save: dict[str, Any] | None = None  # {ability, dc?}
    target: dict[str, Any] = Field(default_factory=dict)
    hit: list[Op] = Field(default_factory=list)
    miss: list[Op] = Field(default_factory=list)
    fail: list[Op] = Field(default_factory=list)
    success: list[Op] = Field(default_factory=list)
    always: list[Op] = Field(default_factory=list)
    uses: int = 0  # a day; 0 = no limit
    recharge: int = 0  # comes back on this or more on a d6
    rest: bool = False  # comes back after a rest
    trigger: str = ""
    # spells
    level: int = 0
    concentration: bool = False
    rounds: int = 0  # how long it lasts, in rounds (0 = at once)
    attacks: int = 1  # beams, rays, darts
    scale: Op = Field(default_factory=dict)  # what a higher slot or level adds
    zone: dict[str, Any] | None = None
    school: str = ""

    def ops(self) -> list[Op]:
        return [*self.hit, *self.miss, *self.fail, *self.success, *self.always]

    def notes(self) -> list[str]:
        return [str(o["text"]) for o in self.ops() if o["op"] == "note"]


def number(word: str) -> int:
    return int(word) if word.isdigit() else NUMBERS.get(word.lower(), 1)


def clean(text: str) -> str:
    return re.sub(r"\s+", " ", text.replace("−", "-").replace("–", "-").replace("\n", " ")).strip()


# --- sentences into ops ---------------------------------------------------------------------

# "12 (2d6 + 5) Fire", "3 Piercing", "8d6 Fire", "3d8 plus your spellcasting ability modifier Cold"
_AMOUNT = (
    r"(?:(?P<flat>\d+) \((?P<dice>\d+d\d+(?: ?[+-] ?\d+)?)\)|(?P<dice2>\d+d\d+(?: ?[+-] ?\d+)?)"
    r"|(?P<flat2>\d+))"
)
_MOD = r"(?P<mod> (?:plus|\+) your spellcasting ability modifier)?"
_DMG = re.compile(
    rf"(?:an extra |extra )?{_AMOUNT}{_MOD} (?P<type>{DAMAGE})"
    rf"(?P<alt>(?:,? (?:{DAMAGE}),?)*(?: or (?:{DAMAGE}))?) damage"
    r"(?P<tail> equal to| plus your spellcasting ability modifier)?"
)
_DMG_TYPED_LATER = re.compile(
    rf"(?P<type>{DAMAGE}) damage equal to {_AMOUNT}(?P<mod> plus your spellcasting ability "
    r"modifier)?"
)
_UNTIL = (
    r"(?P<until> until the (?P<edge>start|end) of (?P<whose>its|their|your|the [\w’' -]+?[’']s?|"
    r"[\w’' -]+?[’']s?) next turn"
    r"| for (?P<dur>\d+) (?P<unit>round|minute|hour|day)s?"
    r"| before the (?P<edge2>start|end) of (?P<whose2>its|their|your) next turn"
    r"| before the end of this turn"
    r"| for the duration| until the spell ends| until the grapple ends"
    r"| until the end of (?:the|its|your) (?:current )?turn)?"
)
_COND = re.compile(
    rf"(?:has|have|gains?|is given|it has|gives? \w+) the (?P<names>(?:{CONDITIONS})"
    rf"(?:(?:, | and |, and | or )(?:the )?(?:{CONDITIONS}))*) conditions?"
    r"(?: \(escape DC (?P<dc>\d+)\))?(?: from (?:one of |both |all )?[\w’' ]+?(?=[,.]))?" + _UNTIL
)
_SAVE_ENDS = re.compile(
    r"(?:(?:and |it |which |the (?:\w+ )?(?:target|creature) |a (?:\w+ )?(?:target|creature) )*"
    r"(?:repeats?|repeating|makes? another \w+ sav\w+(?: throw)?) (?:the sav\w+(?: throw)?)?"
    r"(?:,? at the end of (?:each of )?(?:its|their) (?P<next>next )?turns?)?"
    r"|at the end of each of (?:its|their) turns, (?:the (?:target|creature)|an affected \w+|it|"
    r"a [\w ]+?) (?:repeats?|can repeat) the sav\w+(?: throw)?)"
    r"[^.]*?(?:ending the (?:effect|spell|condition)[^.]*?on a success(?:ful save)?|"
    r"(?:on a success(?:ful save)?|if it succeeds), the (?:spell|effect|condition) ends[^.]*|"
    r"(?=\.|$))",
    re.I,
)
_PUSH = re.compile(
    r"(?:is |are |be |can )?(?P<how>push(?:ed|es)?|pull(?:ed|s)?|mov(?:ed|es))"
    r"(?: the (?:target|creature))? (?:up to )?(?P<feet>\d+) feet"
    r"(?: straight)?(?: horizontally)?(?: directly)?(?: (?P<dir>away from|toward)[\w’' -]*)?"
)
_GUARD = re.compile(
    r"^if (?:the )?(?:target|creature) is (?:an? )?(?P<size>\w+) or smaller(?: creature)?"
    r"(?P<adv> and the [\w’' -]+? had Advantage on the attack roll)?"
    r"(?: and the [\w’' -]+? moved (?P<charge>\d+)\+ feet straight toward it immediately before "
    r"the hit)?, ",
    re.I,
)
_TYPE_GUARD = re.compile(
    r"^if the target is an? (?P<kind>creature|humanoid|undead|construct), ", re.I
)
_SPEED = re.compile(
    r"(?:its|the target[’']s|their|whose|that creature[’']s|a target[’']s) speed (?:is|are) "
    r"(?:(?P<half>halved)|reduced by (?P<less>\d+) feet|(?P<zero>0)|reduced to (?P<zero2>0))"
    + _UNTIL,
    re.I,
)
_NO_REACT = re.compile(r"can[’']t (?:take|make) (?:Reactions|Opportunity Attacks)" + _UNTIL, re.I)
_AC_LESS = re.compile(r"takes? a -(?P<n>\d) penalty to AC" + _UNTIL, re.I)
_MAXHP = re.compile(
    r"(?:its|the target[’']s) Hit Point maximum (?:decreases by|is reduced by) an amount equal to "
    r"the (?P<of>[\w ]*?) ?damage (?:taken|it took)",
    re.I,
)
_EXHAUST = re.compile(r"gains? (?P<n>\d|one) Exhaustion levels?", re.I)
_REGAIN = re.compile(
    r"regains? (?:a number of )?(?:"
    + _AMOUNT
    + r" Hit Points|Hit Points equal to "
    + _AMOUNT.replace("flat", "hflat").replace("dice", "hdice")
    + r")(?P<mod> plus your spellcasting ability modifier)?",
    re.I,
)
_TEMP = re.compile(
    r"gains? (?:" + _AMOUNT + r" Temporary Hit Points|a number of Temporary Hit Points equal to "
    + _AMOUNT.replace("flat", "hflat").replace("dice", "hdice")
    + r")(?P<mod> plus your spellcasting ability modifier)?",
    re.I,
)  # fmt: skip
_DISADV = re.compile(
    r"(?:the (?:target|creature)|it)? ?has (?P<way>Disadvantage|Advantage) on (?P<on>the next "
    r"attack roll it makes|its next attack roll|saving throws to maintain Concentration|attack rolls|attack rolls and ability checks|"
    r"ability checks and attack rolls|saving throws|ability checks)" + _UNTIL,
    re.I,
)
_NO_HEAL = re.compile(r"can[’']t regain Hit Points", re.I)
_BREAKS = re.compile(
    r",? which ends early if the target takes (?:any )?damage[^.]*|"
    r",? until it takes damage,? or until [^.]*",
    re.I,
)
# what a sentence says holds only while something before it does
_WHILE = re.compile(
    r"^(?:until the (?P<grapple>grapple) ends|until the curse ends|until this poison ends|"
    r"while (?:the target is )?(?:poisoned|grappled|cursed|wounded|deafened)|"
    r"while it has the poisoned condition|while (?:the \w+ is )?attached(?: to a target)?),? ",
    re.I,
)
_HALF = re.compile(r"^half (?:as much )?damage(?: only)?\.?$|^half damage only\.?$", re.I)
_CANT_AGAIN = re.compile(
    r"^the [\w’' -]+? can[’']t (?:take|use) this (?:\w+ )*?action again until the start of its "
    r"next turn\.?$",
    re.I,
)
# words that carry no rule of their own once the ops beside them are read
_FILLER = re.compile(
    r"\b(?:the|a|an|and|or|it|its|target|targets|creature|takes?|taking|plus|if|is|also|then|"
    r"has|that|of|to|on|each|in|from|with|by|for|both|instead|while|until|when|which|"
    r"straight|itself|be|succeeds?|success|automatically|after|minutes?|\d+|swarm|"
    r"dragon|horizontally|away|immediately|before|hit)\b|[\W_]",
    re.I,
)

Until = dict[str, Any]


def until_of(m: re.Match[str]) -> Until:
    """A duration phrase as `{kind, rounds?}`; none written lasts as long as its source says."""
    phrase = m.group("until") or ""
    if not phrase:
        return {}
    if edge := m.group("edge") or m.groupdict().get("edge2"):
        whose = (m.group("whose") or m.groupdict().get("whose2") or "").lower()
        mine = whose in ("its", "their") or "target" in whose or "creature" in whose
        return {"kind": edge, "whose": "target" if mine else "source"}
    if m.group("dur"):
        per = {"round": 1, "minute": 10, "hour": 600, "day": 14400}[m.group("unit")]
        return {"kind": "rounds", "rounds": int(m.group("dur")) * per}
    if "grapple" in phrase:
        return {"kind": "grapple"}
    if "turn" in phrase:
        return {"kind": "turn"}
    return {"kind": "duration"}


def dice_of(m: re.Match[str], prefix: str = "") -> str:
    g = m.groupdict()
    raw = g.get(f"{prefix}dice") or g.get(f"{prefix}dice2")
    raw = raw or g.get(f"{prefix}flat") or g.get(f"{prefix}flat2") or "0"
    return re.sub(r"\s", "", raw)


def sentences(text: str) -> list[str]:
    text = re.sub(r"\b(ft|lb|vs)\.", r"\1", clean(text))
    return [s.strip() for s in re.split(r"(?<=[.!])\s+(?=[A-Z])", text) if s.strip()]


def read(text: str) -> list[Op]:
    """A stretch of rule text as ops, in order; whatever isn't understood stays as notes."""
    out: list[Op] = []
    guard: Op = {}
    branch: Op | None = None
    for sentence in sentences(text):
        if m := _AT_ZERO.match(sentence):  # the rest of the paragraph is for whoever fell
            guard = {"if_dropped": True}
            out.append({"op": "stabilize", **guard})
            sentence = "The target " + m["rest"]
        if m := _FEW_HP.match(sentence):
            then = {"dies": [{"op": "slay"}], "drops to 0 Hit Points": [{"op": "slay", "falls": 1}]}
            what = m["rest"].rstrip(".")
            ops = then.get(what) or _sentence("The target " + m["rest"], [])
            branch = {"op": "if_hp", "max": int(m["hp"]), "then": ops, "else": []}
            out.append({**branch, **guard})
            branch = out[-1]
            continue
        if branch is not None and (m := _ELSE.match(sentence)):
            branch["else"] = _sentence("The target takes " + m["rest"], [])
            branch = None
            continue
        out += [{**o, **guard} for o in _sentence(sentence, out)]
    return out


_AT_ZERO = re.compile(
    r"^if (?:this damage reduces the target to 0 Hit Points|the target is reduced to 0 Hit Points by "
    r"this attack),? the target becomes Stable,? (?:and it|but) (?P<rest>.+)$",
    re.I,
)
_FEW_HP = re.compile(
    r"^if the (?:target|creature) has (?P<hp>\d+) Hit Points or fewer, it (?P<rest>.+)$", re.I
)
_ELSE = re.compile(r"^(?:otherwise, the target takes|it otherwise takes) (?P<rest>.+)$", re.I)


def _left_behind(s: str) -> Op:
    """What a teleport does to those around the space it left."""
    m = re.search(
        rf"each creature within (\d+) feet of the space it left takes \d+ \((\d+d\d+)\) ({DAMAGE})",
        s,
    )
    return {"left": {"feet": int(m[1]), "dice": m[2], "type": m[3].lower()}} if m else {}


_ME = r"(?:the |it\b|an? )?[\w’' -]*?"
_DO: tuple[tuple[re.Pattern[str], Any], ...] = (
    # moving and striking again
    (
        re.compile(
            rf"^{_ME} (?:moves?|flies|can fly|can move) up to (?P<half>half )?(?:its|their) "
            r"(?:Fly |Swim |Climb |Burrow )?Speed(?: without provoking Opportunity Attacks)?"
            r"(?:,? and (?:it )?(?:can )?makes? one (?P<atk>[A-Z][\w’' ]*?) attack)?\.?$"
        ),
        lambda m: {
            "op": "do",
            "move": 0.5 if m["half"] else 1.0,
            "free": "without provoking" in m[0],
            # an attack only when the sentence has one: "" would mean any it has
            **({"attack": m["atk"]} if m["atk"] else {}),
        },
    ),
    (
        re.compile(
            rf"^{_ME} makes? (?P<n>one|two|three) (?P<atk>[A-Z]?[\w’' ]*?) ?attacks?"
            r"(?: against (?:the|that|a) [\w ,]+)?\.?$"
        ),
        lambda m: {"op": "do", "attack": m["atk"], "times": number(m["n"])},
    ),
    (
        re.compile(
            rf"^{_ME} (?:uses Spellcasting to cast|casts?) (?:the )?(?P<names>[A-Z][^(,.]*?"
            r"(?:, [A-Z][^(,.]*?)*(?:,? or [A-Z][^(,.]*?)?)(?: spell)?(?: \(level (?P<lvl>\d)"
            r" version\))?(?: on itself)?(?:, (?:requiring|using|and it can fly)[^.]*)?\.?$"
        ),
        lambda m: {
            "op": "cast",
            "spells": [x.strip() for x in re.split(r", (?:or )?| or ", m["names"])],
            "level": int(m["lvl"] or 0),
            **({"then_fly": 0.5 if "half" in m[0] else 1.0} if "it can fly" in m[0] else {}),
        },
    ),
    (
        re.compile(
            rf"^{_ME} takes? the (?P<a>(?:Dash|Disengage|Hide|Dodge)(?:(?:, | or | and |, or )"
            r"(?:Dash|Disengage|Hide|Dodge))*) actions?\.?$"
        ),
        lambda m: {
            "op": "take",
            "actions": [x.lower() for x in re.findall(r"Dash|Disengage|Hide|Dodge", m["a"])],
            "all": " and " in m["a"],
        },
    ),
    (
        re.compile(
            rf"^{_ME} (?:can )?(?:magically )?teleports?(?: itself)?[^.]*? (?:up to )?(?P<ft>\d+) feet"
            r"[^.]*?(?:,? and (?:it )?(?:can )?makes? one (?P<atk>[A-Z][\w’' ]*?) attack)?\.?$"
        ),
        lambda m: {
            "op": "teleport",
            "feet": int((re.search(r"up to (\d+) feet", m[0]) or [0, m["ft"]])[1]),
            "attack": m["atk"] or "",
            **_left_behind(m[0]),
        },
    ),
    (
        re.compile(rf"^{_ME} adds (?P<n>\d+) to its AC against that attack[^.]*\.?$"),
        lambda m: {"op": "parry", "ac": int(m["n"])},
    ),
    (
        re.compile(
            r"^(?:the target|and it|it) can[’']t regain Hit Points(?: until [^.]*)?\.?$",
            re.I,
        ),
        lambda m: {"op": "mod", "mods": [{"k": "no_heal"}], "until": {"kind": "with_last"}},
    ),
    (
        re.compile(rf"^(?:the target is swallowed by|{_ME} swallows the target)[^.]*\.?$", re.I),
        lambda m: {"op": "swallow"},
    ),
    (
        re.compile(
            rf"^(?:while swallowed|a swallowed (?:creature|target)|(?:while the target is )swallowed)"
            rf"[^.]*?takes [^(]*\((?P<d>[^)]+)\) (?P<t>{DAMAGE}) damage at the start of each of "
            r"[^.]*turns\.?$",
            re.I,
        ),
        lambda m: {"op": "belly", "dice": m["d"].replace(" ", ""), "type": m["t"].lower()},
    ),
    (
        re.compile(
            rf"^if {_ME} takes (?P<n>\d+) damage or more on a single turn[^.]*regurgitate[^.]*\.?$",
            re.I,
        ),
        lambda m: {
            "op": "regurgitate",
            "damage": int(m["n"]),
            "dc": int((re.search(r"DC (\d+)", m[0]) or [0, 15])[1]),
        },
    ),
    (
        re.compile(rf"^if {_ME} dies, (?:any|a) swallowed creature[^.]*\.?$", re.I),
        lambda m: {"op": "belly_opens"},
    ),
    (
        re.compile(
            rf"^{_ME} regains? Hit Points equal to (?:that amount|the damage dealt)\.?$", re.I
        ),
        lambda m: {"op": "drain"},
    ),
    (
        re.compile(
            rf"^(?:the target|{_ME}) is immune to [^.]*? for (?:the next )?24 hours\.?$", re.I
        ),
        lambda m: {"op": "immune_after"},
    ),
    (
        re.compile(
            r"^(?:any equipment it is|its (?:game )?statistics|other than its size|being underwater "
            r"doesn|its game statistics)[^.]*\.?$",
            re.I,
        ),
        lambda m: {"op": "flavor", "text": m[0]},
    ),
)


def _sentence(raw: str, before: list[Op]) -> list[Op]:
    s = raw
    for pattern, make in _DO:
        if m := pattern.match(s):
            did: Op = make(m)
            fly = did.pop("then_fly", None)
            return [did, {"op": "do", "move": fly, "free": False}] if fly else [did]
    if m := re.match(r"^the target dies, and the [\w’' -]+ regains \d+ \((\d+d\d+)\) hit points", s,
                     re.I):  # fmt: skip
        return [{"op": "heal", "dice": m[1], "me": True}, {"op": "slay"}]
    if re.match(r"^this effect ends for the target if it takes damage", s, re.I):
        for o in before:
            if o["op"] == "condition":
                o["breaks_on_damage"] = True
        return [{"op": "note", "text": raw, "partial": True}]  # somebody may also wake it
    if m := re.match(r"^half damage,? and (.+)$", s, re.I):
        return [{"op": "half"}, *_sentence(m[1][:1].upper() + m[1][1:], before)]
    if re.match(
        r"^the target can[’']t take reactions; its speed is halved; and it can take", s, re.I
    ):
        return [{"op": "mod", "until": {}, "mods": [
            {"k": "no_reactions"}, {"k": "speed_mult", "v": 0.5}, {"k": "one_act"}]}]  # fmt: skip
    if m := re.match(r"^the target has disadvantage on strength-based d20 tests and subtracts "
                     r"\d+ \((\d+d\d+)\) from its damage rolls\.?$", s, re.I):  # fmt: skip
        return [{"op": "mod", "until": {}, "mods": [
            {"k": "dis", "on": "attack:str"}, {"k": "dis", "on": "check:str"},
            {"k": "dis", "on": "save:str"}, {"k": "damage", "dice": f"-{m[1]}"}]}]  # fmt: skip
    if m := re.match(r"^until the end of its next turn, the target rolls (\d+d\d+) whenever it makes",
                     s, re.I):  # fmt: skip
        return [{"op": "mod", "until": {"kind": "end", "whose": "target"}, "mods": [
            {"k": "attack", "dice": f"-{m[1]}"}, {"k": "check", "dice": f"-{m[1]}"}]}]  # fmt: skip
    if m := re.match(r"^while wounded, the target loses \d+ \((\d+d\d+)\) hit points at the start",
                     s, re.I):  # fmt: skip
        return [{"op": "bleed", "dice": m[1]}]
    if m := re.match(r"^the target[’']s hit point maximum decreases by an amount equal to the (\w+) "
                     r"damage taken, and [^.]* regains hit points equal to that amount", s, re.I):  # fmt: skip
        of = {"type": m[1].lower()}
        return [{"op": "max_hp_loss", **of}, {"op": "drain", **of}]
    if re.match(r"^the wound closes after|^the target receives an infernal wound", s, re.I):
        return [{"op": "flavor", "text": raw}]
    if m := re.match(r"^otherwise, the target takes \d+ \((\d+d\d+)\) (\w+) damage", s, re.I):
        return [{"op": "damage", "dice": m[1], "type": m[2].lower(), "otherwise": True}]
    if re.match(r"^a creature dies and turns to dust|^the target dies if (?!this reduces)|^if the target is reduced to 0"
                r" hit points by this[^.]*dies", s, re.I):  # fmt: skip
        return [{"op": "dies_at_zero"}]
    s = re.sub(r",? at which point (?:it|the target) repeats the save", " , and it repeats the save"
               " at the end of its next turn", s)  # fmt: skip
    s = re.sub(
        r", when it repeats the save", " , and it repeats the save at the end of its next turn", s
    )
    if _HALF.match(s):
        return [{"op": "half"}]
    if _CANT_AGAIN.match(s):
        return [{"op": "once_a_round"}]
    if re.match(r"^After 1 minute, (?:it|the target) succeeds automatically\.?$", s, re.I):
        for o in before:
            if o.get("save_ends"):
                o["max_rounds"] = 10
        return []
    if re.match(r"^This effect lasts until the end of its next turn\.?$", s, re.I):
        for o in before:
            if o["op"] in ("condition", "mod") and not o.get("until"):
                o["until"] = {"kind": "end", "whose": "target"}
        return []
    if re.match(
        r"^if the target is an? \w+, (?:it is|they are) subjected to the following", s, re.I
    ):
        return [{"op": "only", "kind": s.split(",")[0].split()[-1].lower()}]
    held: Until = {}  # what this sentence lasts as long as
    if m := _WHILE.match(s):
        held = {"kind": "grapple" if m["grapple"] or "grappled" in m[0].lower() else "with_last"}
        s = s[m.end() :]
        s = s[:1].upper() + s[1:]
    guard: Op = {}
    if m := _GUARD.match(s):
        guard["size_max"] = m["size"].lower()
        if m["charge"]:
            guard["charge"] = int(m["charge"])
        if m["adv"]:
            guard["with_advantage"] = True
        s = s[m.end() :]
    elif m := _TYPE_GUARD.match(s):
        if m["kind"].lower() != "creature":
            guard["kind"] = m["kind"].lower()
        s = s[m.end() :]
    ops: list[tuple[int, Op]] = []
    rest = s

    def take(m: re.Match[str], op: Op) -> None:
        nonlocal rest
        ops.append((m.start(), {**op, **guard}))
        rest = rest[: m.start()] + "\x00" * (m.end() - m.start()) + rest[m.end() :]

    for m in _DMG_TYPED_LATER.finditer(s):
        op: Op = {"op": "damage", "dice": dice_of(m), "type": m["type"].lower()}
        if m["mod"]:
            op["mod"] = True
        take(m, op)
    for m in _DMG.finditer(rest):
        op = {"op": "damage", "dice": dice_of(m), "type": m["type"].lower()}
        if m["alt"]:
            op["types"] = [op["type"], *(t.lower() for t in re.findall(DAMAGE, m["alt"]))]
        if m["mod"] or "modifier" in (m["tail"] or ""):
            op["mod"] = True
        tail = s[m.end() :]
        other = re.match(
            r" if the (?:(?P<adv>[\w ]+ had Advantage on the attack roll)|(?P<me>swarm is Bloodied)|"
            r"(?P<them>target is Bloodied)|(?P<held>target is Grappled by the [\w’' -]+?(?=[—,.]))|[\w ]+? moved (?P<feet>\d+)\+ feet straight toward[^.,]*)",
            tail,
        )
        if (
            other and ops and re.search(r"(?:,? |—)or $", s[: m.start()])
        ):  # in the first one's place
            when: Op = (
                {"if_advantage": True}
                if other["adv"]
                else {"if_bloodied": True}
                if other["me"]
                else {"if_target_bloodied": True}
                if other["them"]
                else {"if_grappled": True}
                if other["held"]
                else {"charge": int(other["feet"])}
            )
            ops[-1][1]["instead"] = {"dice": op["dice"], **when}
            end = m.end() + other.end()
            rest = rest[: m.start()] + "\x00" * (end - m.start()) + rest[end:]
            continue
        if adv := re.match(r" if the attack roll had Advantage", tail):
            op["if_advantage"] = True
            rest = rest[: m.end()] + "\x00" * adv.end() + rest[m.end() + adv.end() :]
        if bl := re.match(r" if the (?:swarm|[\w ]+) is Bloodied", tail):
            op["if_bloodied"] = True
            rest = rest[: m.end()] + "\x00" * bl.end() + rest[m.end() + bl.end() :]
        if later := re.match(
            r" at the (start|end) of (each of )?(its|the \w+[’']s) (next )?turns?", tail
        ):
            op["later"] = {"edge": later[1], "every": bool(later[2])}
            rest = rest[: m.end()] + "\x00" * later.end() + rest[m.end() + later.end() :]
        take(m, op)
    for m in _COND.finditer(rest):
        for name in re.findall(CONDITIONS, m["names"]):
            op = {"op": "condition", "name": name.lower(), "until": until_of(m)}
            if m["dc"]:
                op["escape"] = int(m["dc"])
            take(m, op)
    for m in _SPEED.finditer(rest):
        mod = (
            {"k": "speed_mult", "v": 0.5}
            if m["half"]
            else {"k": "speed", "v": -int(m["less"])}
            if m["less"]
            else {"k": "speed_mult", "v": 0}
        )
        take(m, {"op": "mod", "mods": [mod], "until": until_of(m)})
    for m in _NO_REACT.finditer(rest):
        take(m, {"op": "mod", "mods": [{"k": "no_reactions"}], "until": until_of(m)})
    for m in re.finditer(r"the \w+ attaches to (?:it|the target)", rest):
        take(m, {"op": "condition", "name": "attached", "until": {}})
    for m in re.finditer(r"pulls each creature Grappled by it up to (\d+) feet[^.]*", rest):
        take(m, {"op": "reel", "feet": int(m[1])})
    for m in _NO_HEAL.finditer(rest):
        take(m, {"op": "mod", "mods": [{"k": "no_heal"}], "until": {}})
    for m in re.finditer(r"is cursed(?P<until> for (?P<dur>\d+) (?P<unit>hour|day)s?)?", rest):
        per = {"hour": 600, "day": 14400}.get(m["unit"] or "", 0)
        until = {"kind": "rounds", "rounds": int(m["dur"]) * per} if per else {}
        take(m, {"op": "condition", "name": "cursed", "until": until})
    for m in _AC_LESS.finditer(rest):
        take(m, {"op": "mod", "mods": [{"k": "ac", "v": -int(m["n"])}], "until": until_of(m)})
    for m in _DISADV.finditer(rest):
        way = "dis" if m["way"].lower().startswith("dis") else "adv"
        on = m["on"].lower()
        mods: list[Op] = []
        lead = re.sub(r" also$", "", s[: m.start()].rstrip().lower())
        owner = re.search(r"(?:^|, | and )the (\w+(?: \w+)?)$", lead)
        mine = bool(owner) and owner[1].split()[-1] not in ("target", "creature")  # type: ignore[index]
        if "concentration" in on:
            mods.append({"k": way, "on": "concentration"})
            on = ""
        if "attack" in on:
            mods.append({"k": way, "on": "attack", **({"once": True} if "next" in on else {})})
        if "check" in on:
            mods.append({"k": way, "on": "check"})
        if "saving" in on:
            mods.append({"k": way, "on": "save"})
        op = {"op": "mod", "mods": mods, "until": until_of(m)}
        take(m, {**op, "me": True} if mine else op)
    for m in _MAXHP.finditer(rest):
        named = m["of"].lower().split()
        kind = named[-1] if named and named[-1].title() in DAMAGE.split("|") else ""
        take(m, {"op": "max_hp_loss", **({"type": kind} if kind else {})})
    for m in _EXHAUST.finditer(rest):
        take(m, {"op": "exhaustion", "n": number(m["n"])})
    for m in _TEMP.finditer(rest):
        dice = dice_of(m) if m["dice"] or m["dice2"] or m["flat"] or m["flat2"] else ""
        take(
            m,
            {"op": "temp", "dice": dice or dice_of(m, "h"), **({"mod": True} if m["mod"] else {})},
        )
    for m in _REGAIN.finditer(rest):
        dice = dice_of(m) if m["dice"] or m["dice2"] or m["flat"] or m["flat2"] else ""
        me = not re.search(r"(?:target|creature)s? $", s[: m.start()], re.I)
        op = {"op": "heal", "dice": dice or dice_of(m, "h"), **({"mod": True} if m["mod"] else {})}
        take(m, {**op, **({"me": True} if me else {})})
    for m in _PUSH.finditer(rest):
        way = "pull" if "pull" in m["how"] or m["dir"] == "toward" else "push"
        take(m, {"op": "move", "way": way, "feet": int(m["feet"])})
    lasting = [o for _, o in ops if o["op"] in ("condition", "mod") or o.get("later")]
    if m := _BREAKS.search(rest):
        for o in lasting[-1:]:
            o["breaks_on_damage"] = True
            rest = rest[: m.start()] + rest[m.end() :]
    if m := re.search(r" until the (start|end) of ([\w’' -]+?[’']s|its|their) next turn", s):
        whose = "target" if m[2] in ("its", "their") or "target" in m[2] else "source"
        for o in lasting:  # said once, for everything in the sentence
            if o["op"] != "damage" and not o.get("until") and not o.get("escape"):
                if o.get("name") != "prone":
                    o["until"] = {"kind": m[1], "whose": whose}
    if "demiplane" in s:
        for o in lasting:
            if o.get("name") == "incapacitated":
                o["name"] = "banished"
    if held:
        for o in lasting:
            if not o.get("until"):
                o["until"] = dict(held)
    if rare := re.search(r"repeats the save (whenever it takes damage|every 24 hours)", s):
        # not at the end of each turn: when it is hurt, or not before the fight is over
        for o in [] if "24" in rare[1] else [o for o in before if o["op"] == "condition"]:
            o["save_on_damage"] = True
    elif m := _SAVE_ENDS.search(rest):
        own = [] if held else [o for _, o in ops if o["op"] in ("condition", "mod")]
        ends = own or [o for o in before if o["op"] in ("condition", "mod")]
        for o in ends:
            o["save_ends"] = "next" if m["next"] else "each"
        if ends:
            rest = rest[: m.start()] + rest[m.end() :]
    found = [o for _, o in sorted(ops, key=lambda x: x[0])]
    left = _FILLER.sub("", rest.replace("\x00", " "))
    if left:
        # the rule's own words, for what the ops beside it don't say
        found.append({"op": "note", "text": raw, **({"partial": True} if found else {})})
    return found


# --- who and where --------------------------------------------------------------------------

_SHAPES = (
    (re.compile(r"(\d+)-foot(?:-radius|-radius,? \d+-foot-high)? (Sphere|Emanation|Cone|Cube)"), 0),
    (re.compile(r"(\d+)-foot-radius,? (\d+)-foot-(?:high|tall) (Cylinder)"), 1),
    (re.compile(r"(\d+)-foot-long,? (\d+)-foot-wide (Line)"), 2),
    (re.compile(r"Line (\d+) feet long and (\d+) feet wide()"), 2),
)


def area_of(text: str) -> dict[str, Any] | None:
    for pattern, kind in _SHAPES:
        if m := pattern.search(text):
            if kind == 0:
                return {"shape": m[2].lower(), "size": int(m[1])}
            if kind == 1:
                return {"shape": "cylinder", "size": int(m[1])}
            return {"shape": "line", "size": int(m[1]), "width": int(m[2])}
    return None


def target_of(text: str) -> dict[str, Any]:
    """Whom a phrase like "each enemy in a 20-foot Emanation originating from the X" reaches."""
    out: dict[str, Any] = {}
    if area := area_of(text):
        out["area"] = area
        at = re.search(r"(?:point|centered on|within|center) [\w’' ]*?within (\d+) feet", text)
        out["range"] = int(at[1]) if at else 0
    elif m := re.search(r"within (\d+) feet", text):
        out["range"] = int(m[1])
    if m := re.search(
        r"\b(one|two|three|four|five|six|up to \w+) (?:creatures?|targets?|\w+)", text
    ):
        out.setdefault("count", number(m[1].replace("up to ", "")))
    if re.search(r"\b(?:each|every) enemy|creatures? of (?:its|your|the \w+[’']s) choice", text):
        out["who"] = "enemy"
    if "has 0 Hit Points" in text:
        out["fallen"] = True
    if "living creature" in text:
        out["spares"] = ["construct", "undead"]
    for word in ("Grappled", "Charmed", "Incapacitated", "Restrained", "Prone", "Unconscious",
                 "Frightened"):  # fmt: skip
        if re.search(rf"\b{word}\b", text):
            out.setdefault("having", []).append(word.lower())
    return out


# --- monsters' actions ----------------------------------------------------------------------

_LABEL = re.compile(
    r"(Melee or Ranged Attack Roll|Melee Attack Roll|Ranged Attack Roll|"
    rf"(?:{_AB}) Saving Throw|Hit or Miss|Hit|Miss|First Failure|Second Failure|"
    r"Failure by 5 or More|"
    r"Failure or Success|Failure|Success|Trigger|Response):"
)


def limits(note: str) -> dict[str, Any]:
    out: dict[str, Any] = {}
    if m := re.search(r"Recharge (\d)(?:[-–]6)?", note):
        out["recharge"] = int(m[1])
    if re.search(r"Recharge after", note):
        out["uses"], out["rest"] = 1, True
    if m := re.search(r"(\d+)/Day", note):
        out["uses"] = int(m[1])
    return out


def compile_action(feature: dict[str, str], cost: str = "action") -> Act:
    """A stat block's entry as an Act."""
    from uro_5e.content import slug

    text = clean(feature["text"])
    # a stat block that leaves its damage type to the table: fire, until someone says otherwise
    text = re.sub(r"damage of the type chosen for the [\w ]+ trait", "Fire damage", text)
    roars = re.split(r"(?:First|Second|Third) Roar\. ", text)
    if len(roars) > 1:
        stages = [compile_action({"name": feature["name"], "text": r}) for r in roars[1:]]
        first = stages[0].model_copy(update={"cost": cost, "text": text, "note": ""})
        first.target = {**first.target, "stages": [s.model_dump() for s in stages]}
        return first.model_copy(update=limits(feature.get("note", "")))
    act = Act(
        id=slug(feature["name"] or "legendary"),
        name=feature["name"],
        cost=cost,
        text=text,
        **limits(feature.get("note", "")),
    )
    parts = _LABEL.split(text)
    lead = parts[0].strip()
    if lead:
        act.always += read(lead)
    second: list[Op] = []
    for label, body in zip(parts[1::2], parts[2::2], strict=True):
        body = body.strip()
        if label.endswith("Attack Roll"):
            act.attack = _attack(label, body)
        elif label.endswith("Saving Throw"):
            ability = ABILITY[label.split()[0].lower()]
            m = re.match(r"DC (\d+)[,.]?\s*(.*)$", body)
            spec = {"ability": ability, "dc": int(m[1]) if m else None}
            if act.attack is not None and act.hit:
                # a save the hit forces: its outcomes go with the hit
                spec["on_hit"] = True
            act.save = spec
            if m and m[2]:
                reach = target_of(m[2])
                act.target = {**act.target, **reach} if act.attack else reach
        elif label == "Hit":
            act.hit += read(body)
        elif label == "Miss":
            act.miss += read(body)
        elif label == "Hit or Miss":
            act.always += read(body)
        elif label in ("Failure", "First Failure"):
            act.fail += read(body)
        elif label == "Failure by 5 or More":
            worse = _sentence_list(body, act.fail)
            act.fail += [{**o, "margin": 5} for o in worse]
        elif label == "Second Failure":
            second = read(body)
        elif label == "Success":
            act.success += read(body)
        elif label == "Failure or Success":
            act.always += read(body)
        elif label == "Trigger":
            act.trigger = body
        elif label == "Response":
            act.always += read(body)
    if second:
        for o in act.fail:
            if o["op"] == "condition":
                o["then"] = second
                o.setdefault("save_ends", "next")
                break
    if m := re.search(r"isn[’']t an? ([A-Z]\w+)(?: or (\w+))?", text):  # whom it passes by
        act.target["spares"] = [x.lower() for x in m.groups() if x]
    if m := re.search(r"\((\w+?)s? succeeds? automatically\)", text):
        act.target["auto_ok"] = [m[1].lower()]
    if act.name == "Swallow":
        _swallow(act)
    _tether(act)
    if area := act.target.get("area"):  # "at a point it can see within 90 feet", said beforehand
        far = re.search(r"at a (?:point|space)[^.]*? within (\d+) feet", lead)
        if far and area["shape"] in ("sphere", "cylinder", "cube") and not act.target.get("range"):
            act.target["range"] = int(far[1])
    return act


def _sentence_list(text: str, before: list[Op]) -> list[Op]:
    out: list[Op] = []
    for s in sentences(text):
        out += _sentence(s, [*before, *out])
    return out


def _swallow(act: Act) -> None:
    """Being swallowed is one thing with its own rules: where it hurts, and how one gets out."""
    ops: list[Op] = [{"op": "swallow"}]
    hurt = re.search(
        rf"takes \d+ \((\d+d\d+)\) ({DAMAGE}) damage(?: plus \d+ \((\d+d\d+)\) ({DAMAGE}) damage)?"
        r"(?: at the (start|end))?",
        act.text[act.text.find("wallowed") :],
    )
    if hurt:
        for dice, kind in ((hurt[1], hurt[2]), (hurt[3], hurt[4])):
            if dice:
                ops.append({"op": "belly", "dice": dice, "type": kind.lower()})
    if m := re.search(r"takes (\d+) damage or more on a single turn.*?DC (\d+) Con", act.text):
        ops.append({"op": "regurgitate", "damage": int(m[1]), "dc": int(m[2])})
    first = [o for o in act.fail if o["op"] == "damage" and not o.get("later")][:1]
    if "Failure:" not in act.text or not re.search(r"Failure: \d+", act.text):
        first = []
    if act.save:
        act.fail = [*first, *ops]
    else:
        act.always = ops
        act.target = {"range": 5, "count": 1, "having": ["grappled"]}


_LOOSE = re.compile(r"DC (\d+) (?:Strength|Dexterity) \((\w+)\) check")


def _tether(act: Act) -> None:
    """How one gets free of what has no end of its own: cut through it, or pull loose."""
    cut = re.search(r"\(AC (\d+)[;,] HP (\d+)|AC (\d+)[;,] HP (\d+)", act.text)
    loose = _LOOSE.search(act.text)
    for o in act.ops():
        if o["op"] != "condition" or endless(o) is False:
            continue
        if loose:
            o["escape_check"] = {"skill": loose[2].lower(), "dc": int(loose[1])}
        elif cut:
            o["destroy"] = {"ac": int(cut[1] or cut[3]), "hp": int(cut[2] or cut[4])}
        elif "rope" in act.text:  # a Rope of Entanglement: AC 20, 20 Hit Points
            o["destroy"] = {"ac": 20, "hp": 20}
        elif "detach" in act.text:  # by an action, and no roll
            o["escape_check"] = {"skill": "athletics", "dc": 1}
        elif re.search(r"Concentration ends on this effect", act.text):
            o["breaks_on_act"] = True


def endless(o: Op) -> bool:
    """A condition nothing ever ends: fine for being Prone, a fault for most others."""
    return (
        o["op"] == "condition"
        and not any(o.get(k) for k in ("until", "save_ends", "escape", "escape_check", "destroy", "save_on_damage",
                                       "breaks_on_act", "breaks_on_damage"))
        and o["name"] not in ("prone", "petrified", "cursed", "exhaustion")
    )  # fmt: skip


def _attack(label: str, body: str) -> dict[str, Any]:
    kind = "both" if "or" in label.split() else label.split()[0].lower()
    out: dict[str, Any] = {"kind": kind, "bonus": 0, "reach": 5, "range": 0, "long": 0}
    if m := re.search(r"([+-]\d+)", body):
        out["bonus"] = int(m[1])
    if m := re.search(r"reach (\d+)", body):
        out["reach"] = int(m[1])
    if m := re.search(r"range (\d+)(?:/(\d+))?", body):
        out["range"], out["long"] = int(m[1]), int(m[2] or m[1])
    if m := re.search(r"\(with Advantage (?:if|during) ([^)]+)\)", body):
        out["advantage_if"] = (
            "grappled" if "Grappled by" in m[1] else "first_round" if "first round" in m[1]
            else "hurt"
        )  # fmt: skip
    elif "with Advantage" in body:
        out["advantage"] = True
    return out


_COUNT = r"(one|two|three|four|five|six|seven|eight|\d+)"


def compile_multiattack(text: str, names: list[str]) -> dict[str, Any]:
    """What a Multiattack is: the `ways` it can go, and what may take an attack's place.

    A way is a list of steps in the order written: `{"atk": [names]}` is one attack with any of
    them, `{"use": [names], "one": True}` an action used along the way (one of several)."""
    text = clean(text)
    known = sorted(names, key=len, reverse=True)
    said = sentences(text)
    out: dict[str, Any] = {"ways": [], "swap": [], "swap_n": 1}

    def named(part: str) -> list[str]:
        """The actions a phrase names, the longest first and no name inside another."""
        found = []
        for n in known:
            if m := re.search(rf"(?<![\w’]){re.escape(n)}(?![\w’])", part):
                found.append((m.start(), n))
                part = part[: m.start()] + "\x00" * len(n) + part[m.end() :]
        return [n for _, n in sorted(found)]

    step = re.compile(
        rf"{_COUNT} (?:other )?attacks?,? using (?P<mix>[^.]+?)(?: in any combination|$)"
        rf"|as many (?P<heads>[A-Z]\w+) attacks as it has heads"
        rf"|{_COUNT.replace('(', '(?P<n>', 1)} (?P<name>[A-Z][\w’' -]*?) attacks?\b"
        r"|(?:can )?uses? (?:either )?(?P<use>[^.]+?)(?= if available|, and makes|,? and (?:it )?makes|$)"
    )
    for way in re.split(r", or it (?=makes)| or (?=uses )", said[0].rstrip(".") if said else ""):
        if " if it used " in way:
            continue
        steps: list[dict[str, Any]] = []
        for m in step.finditer(way):
            if m["mix"]:
                steps += [{"atk": named(m["mix"])}] * number(m[1])
            elif m["heads"]:
                steps += [{"atk": named(m["heads"])}] * 5
            elif m["name"]:
                if got := named(m["name"]):
                    steps += [{"atk": got}] * number(m["n"])
            elif got := named(m["use"]):
                times = 2 if m["use"].endswith("twice") else 1
                steps += [{"use": got, "one": " or " in m["use"]}] * times
        if not steps and (m2 := re.search(rf"makes {_COUNT} attacks?", way)):
            steps = [{"atk": named(text) or known}] * number(m2[1])
        if steps:
            out["ways"].append(steps)
    if m3 := re.search(r"replace (one|two|any|the \w+) attacks? with (.+?)\.(?: |$)", text + " "):
        out["swap"] = named(m3[2])
        out["swap_n"] = 2 if m3[1] == "two" else 1
        if cast := re.search(r"cast ([A-Z][\w’ ]+?)(?: \(level (\d)|$|\)| or )", m3[2]):
            out["spell"], out["spell_level"] = cast[1], int(cast[2] or 0)
    return out


def compile_spellcasting(text: str) -> dict[str, Any]:
    """A stat block's Spellcasting: its DC, its attack bonus and `{spell id: uses a day}`."""
    from uro_5e.content import find

    text = clean(text)
    out: dict[str, Any] = {"dc": 0, "bonus": 0, "ability": "", "spells": {}, "levels": {}}
    if m := re.search(rf"using ({_AB}) as the spellcasting ability", text):
        out["ability"] = ABILITY[m[1].lower()]
    if m := re.search(r"spell save DC (\d+)", text):
        out["dc"] = int(m[1])
    if m := re.search(r"([+-]\d+) to hit with spell attacks", text):
        out["bonus"] = int(m[1])
    marks = list(re.finditer(r"(At Will|(\d)/Day(?: Each)?):", text))
    for i, mark in enumerate(marks):
        end = marks[i + 1].start() if i + 1 < len(marks) else len(text)
        listed = re.sub(r"\([^)]*\)", lambda m: m[0].replace(",", ";"), text[mark.end() : end])
        for item in listed.split(","):
            m = re.match(r"\s*([^(]+?)\s*(?:\((.*)\))?\.?\s*$", item)
            spell = find("spells", m[1]) if m else None
            if m and spell:
                out["spells"][spell["id"]] = int(mark[2] or 0)
                if level := re.search(r"level (\d)", m[2] or ""):
                    out["levels"][spell["id"]] = int(level[1])
    return out


# --- spells ---------------------------------------------------------------------------------

_SAVE_SENT = re.compile(
    rf"(?:mak(?:e|es|ing)|succeed on|succeeds on|must succeed on|attempt) an? ({_AB})(?: or (?:{_AB}))?"
    r" sav(?:e|ing throw)",
    re.I,
)
_ON_FAIL = re.compile(
    r"(?:^|\. |, )(?:on a fail(?:ed save|ure)|if (?:it|the \w+) fails(?: (?:the|this) \w+)?),? ",
    re.I,
)
_ON_OK = re.compile(r"(?:^|\. |, )on a success(?:ful (?:save|one))?,? ", re.I)
_HALF_OK = re.compile(
    r"\s*on a failed save(?:,)? or half as much damage(?: \w+)? on a successful one", re.I
)


def compile_spell(row: dict[str, Any]) -> Act:
    text = clean(" ".join(row["text"]))
    time = row["casting_time"]
    cost = (
        "bonus"
        if time.startswith("Bonus")
        else "reaction"
        if time.startswith("Reaction")
        else "action"
        if time.startswith("Action")
        else "long"
    )
    act = Act(
        id=row["id"],
        name=row["name"],
        cost=cost,
        text=text,
        level=row["level"],
        school=row["school"].lower(),
        concentration="Concentration" in row["duration"],
        rounds=duration_rounds(row["duration"]),
        trigger=time.split("which you take ", 1)[1] if "which you take " in time else "",
    )
    act.target = _spell_target(row, text)
    if re.search(r"ranged spell attack", text, re.I):
        act.attack = {"kind": "ranged", "range": act.target.get("range", 0), "reach": 5}
    elif re.search(r"melee spell attack", text, re.I):
        act.attack = {"kind": "melee", "reach": 5, "range": 0}
    if m := re.search(r"(three|two|four|\w+) (?:fiery rays|rays|darts|beams)", text):
        act.attacks = NUMBERS.get(m[1].lower(), 1)
    if m := _SAVE_SENT.search(text):
        act.save = {"ability": ABILITY[m[1].lower()], "dc": None}
    _spell_ops(act, text)
    act.scale = _scaling(row, act)
    return act


def duration_rounds(text: str) -> int:
    m = re.search(r"(\d+) (round|minute|hour|day)", text)
    if not m:
        return 0 if text == "Instantaneous" else 14400
    return int(m[1]) * {"round": 1, "minute": 10, "hour": 600, "day": 14400}[m[2]]


def _spell_target(row: dict[str, Any], text: str) -> dict[str, Any]:
    out: dict[str, Any] = {}
    m = re.match(r"(\d+) (feet|mile)", row["range"])
    out["range"] = int(m[1]) * (5280 if m[2] == "mile" else 1) if m else 0
    if row["range"] == "Touch":
        out["range"] = 5
    if row["range"] == "Self":
        out["self"] = True
    if area := area_of(text):
        out["area"] = area
    elif m := re.search(
        r"(?:choose |target |up to )(up to )?(one|two|three|four|five|six|ten|twelve) "
        r"(?:\w+ )?(?:creatures|targets|humanoids|beasts)", text, re.I
    ):  # fmt: skip
        out["count"] = number(m[2])
    elif re.search(r"one creature|a creature|a willing creature|the target|a target|a humanoid",
                   text, re.I):  # fmt: skip
        out["count"] = 1
    if re.search(r"\bwilling creature|creatures? of your choice regains?|you touch a creature and",
                 text, re.I):  # fmt: skip
        out["who"] = "ally"
    if re.search(r"creatures? of your choice|enem(?:y|ies)", text, re.I) and out.get("area"):
        out["who"] = "enemy"
    return out


def _spell_ops(act: Act, text: str) -> None:
    """Splits a spell's prose at its rolls and reads each part."""
    where = act.always
    for s in sentences(text):
        if act.attack and re.search(r"spell attack", s, re.I) and "damage" not in s:
            where = act.hit
            continue
        if act.attack and re.match(r"on a hit,? ", s, re.I):
            where = act.hit
            where += read(re.sub(r"^on a hit,? ", "The target ", _that(s), flags=re.I))
            continue
        if act.attack and re.match(r"on a miss,? ", s, re.I):
            act.miss += read(s)
            continue
        if m := _SAVE_SENT.search(s):
            half = _HALF_OK.search(s)
            if half:
                act.fail += read(
                    re.sub(r"^.*?saving throw,?\s*", "The target ", s[: half.start()], flags=re.I)
                )
                act.success.append({"op": "half"})
            elif re.search(r"saving throw or (?:be |take |have )?", s, re.I):
                tail = re.split(r"saving throw or ", s, flags=re.I)[1]
                tail = re.sub(r"^take ", "takes ", tail)
                tail = re.sub(r"^have ", "has ", tail)
                act.fail += read("The target " + tail)
            else:
                rest = s[m.end() :].strip(" .")
                if _FILLER.sub("", rest) and "damage" in rest:
                    act.fail += read(rest)
            where = act.fail
            continue
        if m := _ON_FAIL.search(s):
            half = re.search(r",? (?:and|or) half as much(?: damage)?[^.]*", s, re.I)
            body = s[m.end() : half.start()] if half else s[m.end() :]
            act.fail += read(body[:1].upper() + body[1:])
            if half:
                act.success.append({"op": "half"})
            where = act.fail
            continue
        if m := _ON_OK.search(s):
            if re.search(r"half as much|half the damage|half damage", s, re.I):
                act.success.append({"op": "half"})
            else:
                act.success += read(s[m.end() :][:1].upper() + s[m.end() :][1:])
            continue
        where += _sentence(s, where)


def _that(s: str) -> str:
    return re.sub(r"^(on a hit,? )(?:the target|the creature|it) ", r"\1", s, flags=re.I)


def _scaling(row: dict[str, Any], act: Act) -> Op:
    text = clean(row["higher"])
    if not text:
        return {}
    out: Op = {}
    if row["level"] == 0:
        if m := re.search(r"by (\d+d\d+)", text):
            out["cantrip"] = m[1]
        elif re.search(r"beam|creates? (?:two|more)", text):
            out["cantrip_attacks"] = True
        return out or {"text": text}
    if m := re.search(
        r"(?:damage|healing|Hit Points)[^.]*?increases? by (\d+d\d+|\d+) for each", text
    ):
        out["dice"] = m[1]
    if re.search(r"one (?:additional|more) (?:creature|target|humanoid|beast)", text, re.I):
        out["count"] = 1
    if re.search(r"one (?:additional|more) (?:ray|dart)", text, re.I):
        out["attacks"] = 1
    return out or {"text": text}


@cache
def spell(spell_id: str) -> Act:
    from uro_5e.content import table
    from uro_5e.spellbook import refine

    return refine(compile_spell(table("spells")[spell_id]))


class Stat(BaseModel):
    """A monster's compiled actions."""

    actions: list[Act] = Field(default_factory=list)
    bonus: list[Act] = Field(default_factory=list)
    reactions: list[Act] = Field(default_factory=list)
    legendary: list[Act] = Field(default_factory=list)
    legendary_uses: int = 0
    multi: dict[str, Any] = Field(default_factory=dict)
    casting: dict[str, Any] = Field(default_factory=dict)


@cache
def monster(monster_id: str, change: str = "") -> Stat:
    """What a stat block can do. `change` is what sets this one apart from it (D-163), as
    `foes.key_of` writes it."""
    from uro_5e.foes import block

    row = block(monster_id, json.loads(change) if change else None)
    stat = Stat()
    groups = (
        ("actions", "action", stat.actions),
        ("bonus_actions", "bonus", stat.bonus),
        ("reactions", "reaction", stat.reactions),
        ("legendary_actions", "legendary", stat.legendary),
    )
    for key, cost, into in groups:
        for f in row.get(key, []):
            if f["name"] == "Multiattack":
                continue
            if f["name"] == "Spellcasting" or "casts one of the following" in f["text"]:
                casting = compile_spellcasting(f["text"])
                if casting["spells"] and not stat.casting:
                    stat.casting = casting
                    continue
            if key == "legendary_actions" and not stat.legendary_uses:
                m = re.search(r"Uses: (\d)", f["text"])
                stat.legendary_uses = int(m[1]) if m else 3
                if m:
                    continue
            into.append(compile_action(f, cost))
    multi = next((f for f in row.get("actions", []) if f["name"] == "Multiattack"), None)
    if multi:
        stat.multi = compile_multiattack(multi["text"], [a.name for a in stat.actions])
    return stat
