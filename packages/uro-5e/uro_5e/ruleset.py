"""Fifth edition rules as a Uro ruleset (`uro-5e`), from the SRD 5.2.1."""

from __future__ import annotations

import copy
import re
from collections.abc import Callable
from typing import Any, Literal, NamedTuple

from pydantic import BaseModel, ConfigDict, Field, ValidationError, field_validator
from uro_core.domain.events import NoticedCue
from uro_core.rulesets.base import (
    RULESET_API_VERSION,
    Action,
    ActionSpec,
    Affordance,
    Award,
    CharSpec,
    CharSpecError,
    CheckRequest,
    CheckResult,
    Choice,
    ChoiceAnswer,
    Combatant,
    Cue,
    Effect,
    EncounterCtx,
    EncounterOutcome,
    EncounterState,
    SpecProblem,
    ThreatScale,
    split_threat,
)
from uro_core.rulesets.rng import Rng

from uro_5e import character as ch
from uro_5e import fight as fg
from uro_5e import foes as who
from uro_5e import grid, loot, planner, powers, steps
from uro_5e.bodies import (
    REACTIONS,
    Body,
    attacks_of,
    monster_sheet,
    scores,
    spell_numbers,
    weapon_act,
)
from uro_5e.compile import spell
from uro_5e.content import class_spells, find, slug, table, thing
from uro_5e.items import item, worth

Sheet = dict[str, Any]

ATTRIBUTION = (
    "This work includes material from the System Reference Document 5.2.1 (“SRD 5.2.1”) by Wizards "
    "of the Coast LLC, available at https://www.dndbeyond.com/srd. The SRD 5.2.1 is licensed under "
    "the Creative Commons Attribution 4.0 International License, available at "
    "https://creativecommons.org/licenses/by/4.0/legalcode."
)

# creatures common enough for the narrator's reader to name outright; anything else is sized up
_KNOWN = [
    "goblin-warrior",
    "goblin-boss",
    "hobgoblin-warrior",
    "bugbear-warrior",
    "kobold-warrior",
    "gnoll-warrior",
    "skeleton",
    "zombie",
    "ghoul",
    "wight",
    "wraith",
    "shadow",
    "specter",
    "ghost",
    "mummy",
    "vampire-spawn",
    "vampire",
    "lich",
    "wolf",
    "dire-wolf",
    "black-bear",
    "brown-bear",
    "giant-rat",
    "giant-spider",
    "lion",
    "tiger",
    "crocodile",
    "boar",
    "ogre",
    "troll",
    "hill-giant",
    "frost-giant",
    "fire-giant",
    "stone-giant",
    "owlbear",
    "griffon",
    "manticore",
    "wyvern",
    "basilisk",
    "minotaur-of-baphomet",
    "harpy",
    "medusa",
    "mimic",
    "gelatinous-cube",
    "ochre-jelly",
    "gargoyle",
    "imp",
    "quasit",
    "hell-hound",
    "werewolf",
    "priest",
    "cultist",
    "mage",
    "archmage",
    "assassin",
    "knight",
    "noble",
    "scout",
    "spy",
    "young-red-dragon",
    "adult-red-dragon",
    "young-black-dragon",
    "young-green-dragon",
    "air-elemental",
    "earth-elemental",
    "fire-elemental",
    "water-elemental",
    "flesh-golem",
    "stone-golem",
    "treant",
    "unicorn",
]
# what can be looked up: its name, the tables it is in, and what a list says beside the name
_SHELVES: dict[str, tuple[str, tuple[str, ...], tuple[str, ...]]] = {
    "spells": ("Spells", ("spells",), ("level", "school", "classes")),
    "classes": ("Classes", ("classes",), ()),
    "feats": ("Feats", ("feats",), ("category",)),
    "items": ("Magic items", ("magic_items",), ("category", "rarity", "value")),
    "equipment": ("Equipment", ("weapons", "armor", "gear"), ("cost", "weight")),
    "prices": ("Prices and services", ("prices",), ("kind", "cost", "weight")),
    "rules": ("Travel, trade and crafting", ("rules",), ("under",)),
    "conditions": ("Conditions", ("glossary",), ()),
    "glossary": ("Rules glossary", ("glossary",), ()),
    "creatures": ("Creatures", ("monsters",), ("type", "cr")),
}
HURTS = {"damage", "drop", "kill", "prismatic", "divine_word", "max_hp_loss"}


def _row(sheet: Sheet) -> dict[str, Any] | None:
    """A creature's stat block, as this one has it."""
    known = sheet.get("monster", "") in table("monsters")
    return who.block(sheet["monster"], sheet.get("change")) if known else None


def revives(s: Any) -> bool:
    return any(o["op"] == "revive" for o in s.always)


class Gift(NamedTuple):
    """A spell that comes from a thing or a god: its level, and what paying for it does. `pay` may
    refuse it, or answer False when it is spent and comes to nothing."""

    level: int
    pay: Callable[[fg.Play, Body], bool]


def _neediest(some: list[Body], fallen: bool) -> Body | None:
    """Of one actor's bodies (a group is several), the living one worst hurt, or a fallen one."""
    return min(
        (x for x in some if x.dead == fallen), key=lambda x: x.hp / max(1, x.max_hp), default=None
    )


def _materials(sid: str) -> tuple[int, str]:
    """What a spell uses up of things that have a price, in copper pieces, and its words."""
    text = str(table("spells")[sid]["components"])
    head, used, _ = text.partition("which the spell consumes")
    if not used:
        return 0, ""
    worth = [int(n.replace(",", "")) * 100 for n in re.findall(r"worth ([\d,]+)\+? GP", head)]
    worth += [int(n) for n in re.findall(r"(\d+) Copper Pieces", head)]
    words = head.partition("(")[2].removesuffix("all of ").strip(" ,")
    return (sum(worth) if "all of" in head else worth[-1] if worth else 0), words


# What a trap costs by level (1, 5, 11, 17): its DC and its dice, from the SRD's example traps
# (Poisoned Needle for a nuisance, Collapsing Roof for a deadly one).
HARM = {
    "nuisance": ((11, "1d10"), (13, "2d10"), (15, "4d10"), (17, "10d10")),
    "deadly": ((13, "2d10"), (15, "4d10"), (17, "10d10"), (19, "18d10")),
}
HARM_KINDS = {
    "fire": {"fire", "flame", "flames", "burning", "lava", "furnace"},
    "poison": {"poison", "poisoned", "venom", "gas", "spores", "toxic", "needle"},
    "cold": {"cold", "ice", "freezing", "frost", "snow", "blizzard", "icy"},
    "acid": {"acid", "acidic", "caustic"},
    "lightning": {"lightning", "shock", "storm"},
    "piercing": {"spike", "spikes", "spiked", "dart", "darts", "arrow", "arrows", "bolt", "spear"},
    "slashing": {"blade", "blades", "scythe", "glass"},
}
_DC = {"easy": 10, "medium": 15, "hard": 20, "very hard": 25}
_ALIAS = {
    **{a: a for a in ch.ABILITIES},
    "strength": "str",
    "dexterity": "dex",
    "constitution": "con",
    "intelligence": "int",
    "wisdom": "wis",
    "charisma": "cha",
}


class Config(BaseModel):
    """A world's settings for these rules (`[ruleset.config]`)."""

    model_config = ConfigDict(extra="forbid")

    advancement: Literal["milestone", "xp", "none"] = Field(
        "milestone",
        description="how levels come: after a number of won fights, by experience points, or never",
    )
    fights_per_level: int = Field(2, ge=1, le=20, description="won fights a milestone takes")
    max_level: int = Field(20, ge=1, le=20)
    auto_level: bool = Field(
        False, description="take levels at once with the usual choices, asking nothing"
    )
    add_items: bool = Field(
        True,
        description="whether a player may have any item the rules know, at the start or later; "
        "without it they begin with what their class could, and the rest comes from the story",
    )
    story_loot: bool = Field(
        True, description="whether what the story gives and takes goes on the sheet by itself"
    )
    costly_materials: bool = Field(
        True,
        description="whether a spell that uses up something with a price takes it from the purse "
        "outside a fight",
    )
    play_monsters: bool = Field(
        False, description="whether a player's character may be a stat block instead of a class"
    )
    foe_levels: Literal["creature", "numbers", "fixed"] = Field(
        "creature",
        description="how a strong or deadly foe keeps up with those it faces, by the SRD's fight "
        "budget: a stranger is a tougher sort of person (creature), or the same sort with other "
        "numbers (numbers), or foes are what they are whoever they meet (fixed)",
    )
    foes: dict[str, who.Kind] = Field(
        default_factory=dict,
        max_length=100,
        description="this world's own kinds of foe, and what weak, strong or deadly makes of each",
    )

    @field_validator("foes")
    @classmethod
    def _kinds(cls, v: dict[str, who.Kind]) -> dict[str, who.Kind]:
        for name, kind in v.items():
            if name != slug(name) or name in who.WORDS:
                raise ValueError(f"{name!r}: a kind is a plain lowercase id, such as `cave-ogre`")
            if not kind.stat_block and name not in table("monsters"):
                raise ValueError(f"{name}: say which `stat_block` it uses")
        return v


class Growth(BaseModel):
    """What an award may hold; a word it doesn't know is a mistake to say, not to pass over."""

    model_config = ConfigDict(extra="forbid")

    levels: int = Field(0, ge=0, le=20)
    xp: int = Field(0, ge=0, le=1_000_000)
    wins: int = Field(0, ge=0, le=100)
    plot: str = Field("", max_length=200)


class Fifth:
    id = "uro-5e"
    version = "1"
    api_version = RULESET_API_VERSION
    credits = ATTRIBUTION
    groups = True  # one sheet may stand for several alike (D-152)

    def __init__(self, config: dict[str, Any] | None = None) -> None:
        self.config = Config.model_validate(config or {})

    # --- schemas ---------------------------------------------------------------------------

    def config_schema(self) -> dict[str, Any]:
        return Config.model_json_schema()

    def spec_schema(self) -> dict[str, Any]:
        return ch.Spec.model_json_schema(by_alias=True)

    def sheet_schema(self) -> dict[str, Any]:
        whole = {"type": "integer"}
        names = {"type": "array", "items": {"type": "string"}}
        return {
            "type": "object",
            "properties": {
                "abilities": {
                    "type": "object",
                    "title": "Abilities",
                    "properties": {a: whole for a in ch.ABILITIES},
                },
                "hp": {**whole, "title": "Hit points"},
                "max_hp": {**whole, "title": "Hit point maximum"},
                "temp": {**whole, "title": "Temporary hit points"},
                "classes": {"type": "object", "title": "Levels", "additionalProperties": whole},
                "slots": {"type": "object", "title": "Spell slots", "additionalProperties": whole},
                "uses": {"type": "object", "title": "Uses left", "additionalProperties": whole},
                "skills": {**names, "title": "Skills"},
                "cantrips": {**names, "title": "Cantrips"},
                "prepared": {**names, "title": "Prepared spells"},
                "weapons": {**names, "title": "Weapons"},
                "exhaustion": {**whole, "title": "Exhaustion"},
                "gold": {**whole, "title": "Gold"},
                "coppers": {**whole, "title": "Copper beside it"},
                "things": {"type": "object", "title": "Carries", "additionalProperties": whole},
                "xp": {**whole, "title": "Experience"},
                "monster": {"type": "string"},
                "dead": {"type": "boolean"},
            },
        }

    def threat_scale(self) -> ThreatScale:
        return ThreatScale(
            words=who.WORDS,
            kinds=tuple(dict.fromkeys((*self.config.foes, *_KNOWN))),
            measures="how dangerous they would be in a fight",
            examples='"a hulking veteran in plate" → strong; "a goblin" → goblin-warrior; '
            '"an ogre twice the size of the others" → deadly ogre; "a frightened child" → harmless',
        )

    # --- characters ------------------------------------------------------------------------

    def new_character(self, spec: CharSpec, rng: Rng) -> Sheet:
        got = ch.Spec.model_validate(spec.data)
        if got.class_:
            if spec.player and not self.config.add_items:
                ch.plain_start(got)
            return self._built(got, rng)
        if got.monster and spec.player and not self.config.play_monsters:
            raise ch.bad("monster", "a player's character has a class here")
        change: dict[str, Any] = {}
        if got.monster:
            monster_id = slug(got.monster)
        else:
            word, kind = split_threat(self.threat_scale(), spec.threat)
            monster_id, change = who.choose(
                word,
                kind,
                kinds=self.config.foes,
                levels=self.config.foe_levels,
                facing=spec.facing,
                side=max(spec.side, spec.count),
            )
        if monster_id not in table("monsters"):
            raise ch.bad("monster", f"{got.monster!r}: no stat block by that name")
        return monster_sheet(monster_id, max(got.count, min(spec.count, 20)), change)

    def looks(self, sheet: Sheet) -> str:
        """What a world says sets this foe apart (D-163), for the narrator."""
        change = sheet.get("change") or {}
        return ", ".join(x for x in (change.get("name", ""), change.get("looks", "")) if x)

    def _built(self, got: ch.Spec, rng: Rng) -> Sheet:
        if got.level + sum(got.multiclass.values()) > self.config.max_level:
            raise ch.bad("level", f"at most {self.config.max_level} here")
        return ch.build(got, rng)

    def creation_guidance(self, spec: CharSpec) -> dict[str, Any] | None:
        """What a build comes to, and what is still left to the usual choice."""
        got = ch.Spec.model_validate(spec.data)
        if not got.class_:
            return {"complete": False, "left": {"class": 1}, "options": {"class": list(ch.CLASSES)}}
        sheet = ch.build(got, Rng(0))
        name = slug(got.class_)
        n_skills, listed = ch.class_skills(name)
        out: dict[str, Any] = {
            "complete": True,
            "points": {
                "spent": ch.points_spent({str(k): v for k, v in got.abilities.items()})
                if got.abilities
                else 27,
                "of": 27,
            },
            "abilities": {
                a: {"score": s, "reads": f"{ch.mod(s):+d}"} for a, s in sheet["abilities"].items()
            },
            "options": {
                "species": list(ch.SPECIES),
                "background": list(ch.BACKGROUNDS),
                "lineage": list(ch._LINEAGES.get(sheet["species"], {})),
                "skills": {"choose": n_skills, "from": listed},
            },
            "sheet": self.sheet_reads(sheet),
        }
        if name in ch.CASTING:
            cantrips, prepared, top = ch.known_spells(name, got.level)
            spells = ch.spell_list(name, got.level)
            out["options"]["cantrips"] = {
                "choose": cantrips + ch.extra_cantrips(sheet, name),
                "from": [s for s, n in spells.items() if n == 0],
            }
            out["options"]["spells"] = {
                "choose": prepared,
                "from": [s for s, n in spells.items() if 0 < n <= top],
            }
        return out

    def progression(self, sheet: Sheet, award: Award) -> Sheet:
        if not sheet.get("classes"):
            return sheet
        new = copy.deepcopy(sheet)
        try:
            grown = Growth.model_validate(award.data)
        except ValidationError as exc:
            raise CharSpecError(
                [
                    SpecProblem(loc=["award", *(str(x) for x in e["loc"])], message=e["msg"])
                    for e in exc.errors()
                ]
            ) from None
        gained, wins = grown.xp, grown.wins
        if plot := grown.plot:  # a plot pays once, however often it ends
            if plot in new.get("plots", []):
                return sheet
            new["plots"] = [*new.get("plots", []), plot][-200:]
            gained += ch.LOW_XP[min(20, ch.total_level(new)) - 1]
            wins += 1
        new["xp"] = int(new.get("xp", 0)) + gained
        new["wins"] = int(new.get("wins", 0)) + wins
        level = ch.total_level(new)
        due = grown.levels
        if self.config.advancement == "xp":
            due += sum(1 for need in ch.XP[level + new["levels_ready"] :] if new["xp"] >= need)
        elif self.config.advancement == "milestone" and new["wins"] >= self.config.fights_per_level:
            new["wins"] = 0
            due += 1
        new["levels_ready"] = max(0, min(self.config.max_level - level, new["levels_ready"] + due))
        while self.config.auto_level and new["levels_ready"]:
            new["levels_ready"] -= 1
            new = loot.wake(ch.level_up(new, "", {}))
        return new

    def award_for(self, plot: dict[str, Any]) -> Award | None:
        """A plot seen to its end is worth one won fight (the owner's call, 2027-01-01)."""
        if self.config.advancement == "none":
            return None
        return Award(data={"plot": str(plot["thread_id"])})

    def catalogue(self, kind: str = "", entry: str = "") -> dict[str, Any] | None:
        """The SRD's own words, to look up. Show `credits` with them."""
        if not kind:
            return {
                "kinds": [
                    {"kind": k, "name": name, "secret": k == "creatures"}
                    for k, (name, _, _) in _SHELVES.items()
                ]
            }
        if kind not in _SHELVES:
            return None
        _, tables, short = _SHELVES[kind]
        shelf = {i: r for t in tables for i, r in table(t).items()}
        if kind == "items":
            shelf = {i: {**r, "value": worth(r)} for i, r in shelf.items()}
        if kind == "conditions":
            mark = " [Condition]"
            shelf = {
                slug(r["name"].removesuffix(mark)): {**r, "name": r["name"].removesuffix(mark)}
                for r in shelf.values()
                if r["name"].endswith(mark)
            }
        if entry:
            row = shelf.get(slug(entry))
            return {**row, "id": slug(entry)} if row else None
        return {
            "entries": [
                {"id": i, "name": r["name"], **{k: r[k] for k in short if k in r}}
                for i, r in shelf.items()
            ]
        }

    def downtime(self, sheet: Sheet, days: int) -> Sheet | None:
        if days < 1 or sheet.get("dead"):
            return None
        new = copy.deepcopy(sheet)
        if new.get("classes"):
            for _ in range(min(days, 10)):
                new = ch.long_rest(new)
        elif new.get("monster"):
            # time mends the hurt, not the dead
            new["hps"] = [new["max_hp"] if n > 0 else 0 for n in new.get("hps", [1])]
            new["hp"], new["uses"] = max(new["hps"]), {}
        return new if new != sheet else None

    # --- what the story gives and takes ----------------------------------------------------

    def cues(self) -> list[Cue]:
        return loot.CUES if self.config.story_loot else []

    def on_cues(self, sheet: Sheet, cues: list[NoticedCue]) -> Sheet | None:
        return loot.told(sheet, cues)

    # --- choices ---------------------------------------------------------------------------

    def pending_choices(self, sheet: Sheet) -> list[Choice]:
        if sheet.get("dead"):
            return []
        if not sheet.get("classes"):
            return [
                Choice(
                    id="class",
                    prompt="Choose a class to begin as an adventurer",
                    options=[{"class": c} for c in ch.CLASSES],
                )
            ]
        out: list[Choice] = []
        if sheet.get("levels_ready"):
            options = [{"class": c, "level": n + 1} for c, n in ch.levels(sheet).items()]
            options += [
                {"class": c, "level": 1}
                for c in ch.CLASSES
                if c not in ch.levels(sheet)
                and not any(
                    ch.multiclass_problem(x, sheet["abilities"]) for x in (*ch.levels(sheet), c)
                )
            ]
            out.append(Choice(id="level", prompt="You have grown: take a level", options=options))
        out.append(
            Choice(
                id="rest",
                standing=True,
                prompt="Rest",
                options=[
                    {"rest": "short", "hit_dice": sum(sheet["hit_dice"].values())},
                    {"rest": "long"},
                    *([{"rest": "rite"}] if sheet["uses"].get("magical-cunning") else []),
                    *[{"rest": "long", "land": x} for x in ch.LANDS if self._landed(sheet)],
                ],
            )
        )
        weapons = [w for w in sheet["weapons"]]
        out.append(
            Choice(
                id="equipment",
                standing=True,
                prompt="What you wear and wield",
                options=[{"wield": w} for w in weapons]
                + [{"armor": a} for a in [*_armors(sheet), ""]]
                + [{"shield": s} for s in (True, False) if _has_shield(sheet)]
                + [{"attune": i} for i in sheet["items"] if self._attunes(i)],
            )
        )
        out.append(
            Choice(
                id="reactions",
                standing=True,
                prompt="What you do without being asked in a fight",
                options=[
                    {"reaction": k, "now": sheet.get("reactions", {}).get(k, v)}
                    for k, v in REACTIONS.items()
                ],
            )
        )
        known = ch.castable(sheet)
        if known:
            out.append(
                Choice(
                    id="cast",
                    standing=True,
                    prompt="Cast a spell outside a fight",
                    options=[
                        {
                            "spell": s,
                            "name": table("spells")[s]["name"],
                            "level": table("spells")[s]["level"],
                            "time": table("spells")[s]["casting_time"],
                            # a fight begins without what was being concentrated on before it
                            "concentration": spell(s).concentration,
                        }
                        for s in known
                    ],
                )
            )
        casters = [c for c in ch.levels(sheet) if c in ch.CASTING]
        for c in casters:
            _, n, top = ch.known_spells(c, ch.levels(sheet)[c])
            free = sheet.get("study", {}).get(c, 0)
            if not free and len(sheet["known"][c]["prepared"]) >= n:
                continue  # nothing to change before the next long rest, or the next level
            out.append(
                Choice(
                    id=f"prepare-{c}",
                    standing=True,
                    prompt=f"The {n} spells you have prepared as a {c}",
                    options=[
                        {"spell": s, "level": lv, "now": s in sheet["known"][c]["prepared"]}
                        for s, lv in ch.spell_list(c, ch.levels(sheet)[c]).items()
                        if 0 < lv <= top
                    ],
                )
            )
        if loot.can_undo(sheet):
            out.append(
                Choice(
                    id="found",
                    standing=True,
                    prompt="The story moved this: take it back if it shouldn't have",
                    options=[{"undo": True, "what": sheet["found"]["said"]}],
                )
            )
        if any(n > 0 for n in sheet["pack"].values()):
            out.append(
                Choice(
                    id="use",
                    standing=True,
                    prompt="Use something you carry",
                    options=[{"item": i, "count": n} for i, n in sheet["pack"].items() if n > 0],
                )
            )
        return out

    def _landed(self, sheet: Sheet) -> bool:
        return bool(sheet.get("subclasses", {}).get("druid") == "circle-of-the-land")

    def _attunes(self, item_id: str) -> bool:
        it = item(item_id)
        return bool(it and it.attunement)

    def answer_choice(self, sheet: Sheet, choice_id: str, answer: dict[str, Any]) -> Sheet:
        return self.choose(sheet, choice_id, answer, {}).sheet

    def choose(
        self, sheet: Sheet, choice_id: str, answer: dict[str, Any], others: dict[str, Sheet]
    ) -> ChoiceAnswer:
        """An answer, for the one who chose, whoever a spell or a potion was for, and the clock."""
        if sheet.get("dead"):
            raise ch.bad("choice_id", "the dead choose nothing")
        try:
            given = _checked(choice_id, answer)
            if choice_id in ("cast", "use"):
                new = copy.deepcopy(sheet)
                if choice_id == "cast":
                    after, helped, _ = self._cast(new, given, others)
                else:
                    name = thing(str(given.get("item", "")))
                    after, helped, _ = self._drink(new, name, others)
                return ChoiceAnswer(sheet=after, others=helped)
            slept = choice_id == "rest" and given.get("rest") == "long"
            return ChoiceAnswer(sheet=self._answer(sheet, choice_id, given), days=int(slept))
        except ValidationError as exc:  # a spec inside an answer: pydantic's words, our refusal
            problems = [
                SpecProblem(loc=[str(x) for x in e["loc"]], message=e["msg"]) for e in exc.errors()
            ]
            raise CharSpecError(problems) from None
        except fg.Refused as exc:  # a potion, a scroll or a spell the rules of a turn refuse
            raise ch.bad(choice_id, str(exc)) from None

    def _answer(self, sheet: Sheet, choice_id: str, answer: dict[str, Any]) -> Sheet:
        new = copy.deepcopy(sheet)
        if choice_id == "class":
            got = ch.Spec.model_validate(answer)
            if not got.class_:
                raise ch.bad("class", f"one of {', '.join(ch.CLASSES)}")
            return self._built(got, Rng(0))
        if choice_id == "level":
            new["levels_ready"] -= 1
            return loot.wake(ch.level_up(new, str(answer.get("class", "")), answer))
        if choice_id == "rest":
            if answer.get("land") and not (answer.get("rest") == "long" and self._landed(new)):
                raise ch.bad("land", "a druid of the land chooses one with a long rest")
            if answer.get("rest") == "long":
                if answer.get("land"):  # a druid of the land chooses anew each morning
                    if answer["land"] not in ch.LANDS:
                        raise ch.bad("land", f"one of {', '.join(ch.LANDS)}")
                    new["options"]["land"] = answer["land"]
                    ch._grow(new)
                return ch.long_rest(new)
            if answer.get("rest") == "rite":
                return ch.rite(new)
            if answer.get("rest") == "short":
                spend = answer.get("hit_dice")
                return ch.short_rest(new, int(spend) if spend is not None else None)
            raise ch.bad("rest", "short or long")
        if choice_id == "equipment":
            return self._equip(new, answer)
        if choice_id == "found":
            if not answer.get("undo"):
                raise ch.bad("undo", "true takes it back; leaving it needs no answer")
            return loot.undo(new)
        if choice_id == "reactions":
            for k, v in answer.items():
                if k not in REACTIONS:
                    raise ch.bad(k, f"one of {', '.join(REACTIONS)}")
                new.setdefault("reactions", {})[k] = v
            return new
        if choice_id.startswith("prepare-"):
            name = choice_id.removeprefix("prepare-")
            if name not in ch.CASTING or name not in ch.levels(new):
                raise ch.bad("choice_id", f"no spells to prepare as a {name}")
            _, n, top = ch.known_spells(name, ch.levels(new)[name])
            listed = ch.spell_list(name, ch.levels(new)[name])
            asked = list(dict.fromkeys(slug(str(s)) for s in answer.get("spells", [])))
            wrong = [s for s in asked if not 0 < listed.get(s, 0) <= top]
            if wrong or len(asked) > n:
                raise ch.bad(
                    "spells",
                    f"{', '.join(wrong)}: not a {name} spell you can prepare"
                    if wrong
                    else f"at most {n}",
                )
            lost = len([s for s in new["known"][name]["prepared"] if s not in asked])
            free = new.get("study", {}).get(name, 0)
            if lost > free:
                when = "a level" if name in ("bard", "sorcerer", "warlock") else "a long rest"
                much = f"replace {free} now, and more" if free else "replace none now, only"
                raise ch.bad("spells", f"you can {much} after {when}")
            if 0 < free < ch.ANY:
                new["study"][name] = free - lost
            new["known"][name]["prepared"] = asked
            ch.together(new)
            return new
        raise ch.bad("choice_id", "no such choice")

    def _equip(self, new: Sheet, answer: dict[str, Any]) -> Sheet:
        if "wield" in answer:
            if answer["wield"] not in [*new["weapons"], "unarmed"]:
                raise ch.bad("wield", "a weapon you carry")
            new["wielded"] = answer["wield"]
        if "armor" in answer:
            if answer["armor"] and answer["armor"] not in _armors(new):
                raise ch.bad("armor", "armour you have")
            new["armors"] = _armors(new)
            new["armor"] = answer["armor"] or None
        if "shield" in answer:
            if answer["shield"] and not _has_shield(new):
                raise ch.bad("shield", "you have none")
            new["has_shield"], new["shield"] = _has_shield(new), bool(answer["shield"])
        if "add" in answer:
            if not self.config.add_items:
                raise ch.bad("add", "what you have comes from the story here")
            new_id = thing(str(answer["add"]))
            if len(new["weapons"]) + len(new["items"]) >= ch.MOST_THINGS:
                raise ch.bad("add", "you carry all you can: drop something first")
            if new_id in table("weapons"):
                if new["weapons"].count(new_id) >= 2:
                    raise ch.bad("add", "you have two of those already")
                new["weapons"].append(new_id)
            elif new_id == "shield":
                new["has_shield"] = new["shield"] = True
            elif new_id in table("armor"):
                new["armors"] = list(dict.fromkeys([*_armors(new), new_id]))
                new["armor"] = new_id
            elif (it := item(new_id)) is not None and it.one_use:
                new["pack"][new_id] = new["pack"].get(new_id, 0) + 1
            elif it is not None or find("gear", new_id):
                if new_id in new["items"]:
                    raise ch.bad("add", "you have that already")
                new["items"].append(new_id)
                ch.carry(new, new_id)
            else:
                raise ch.bad("add", f"{answer['add']!r}: not a thing the rules know")
        if "drop" in answer:
            for box in ("weapons", "items", "attuned"):
                new[box] = [x for x in new[box] if x != answer["drop"]]
            new["pack"].pop(answer["drop"], None)
            new.get("things", {}).pop(answer["drop"], None)
            new["armors"] = [a for a in _armors(new) if a != answer["drop"]]
            if answer["drop"] == "shield":
                new["has_shield"] = new["shield"] = False
            if new["armor"] == answer["drop"]:
                new["armor"] = None
            if new["wielded"] not in new["weapons"]:
                new["wielded"] = new["weapons"][0] if new["weapons"] else "unarmed"
        if "attune" in answer:
            if answer["attune"] not in new["items"] or not self._attunes(answer["attune"]):
                raise ch.bad("attune", "an item you have that needs attunement")
            most = 4 if ch.levels(new).get("rogue", 0) >= 13 else 3
            if answer["attune"] in new["attuned"]:
                new["attuned"].remove(answer["attune"])
            elif len(new["attuned"]) >= most:
                raise ch.bad("attune", f"at most {most} at once")
            else:
                new["attuned"].append(answer["attune"])
        return new

    def _alone(self, sheet: Sheet, rng: Rng) -> tuple[fg.Play, Body]:
        """A character by itself, for the rules that are the same in and out of a fight. Of a
        group, one who is still standing."""
        st = fg.Fight(encounter_id="alone")
        some = fg.bodies_for(Combatant(actor_id="you", team="you", sheet=sheet, is_pc=True))
        body = next((x for x in some if x.hp > 0), some[0])
        body.pos, body.action, body.bonus = (5, 5), 1, 1
        st.bodies[body.id] = body
        st.order = [body.id]
        play = fg.Play(st, rng)
        return play, play.b(body.id)

    def _beside(self, play: fg.Play, others: dict[str, Sheet]) -> dict[str, list[Body]]:
        """Others within reach of someone alone, on their side."""
        out: dict[str, list[Body]] = {}
        for i, (actor_id, sheet) in enumerate(others.items()):
            out[actor_id] = fg.bodies_for(Combatant(actor_id=actor_id, team="you", sheet=sheet))
            for n, x in enumerate(out[actor_id]):
                x.pos = (6 + n, 4 + i)
                play.st.bodies[x.id] = x
        return out

    def _changed(
        self, play: fg.Play, beside: dict[str, list[Body]], others: dict[str, Sheet]
    ) -> dict[str, Sheet]:
        """The sheets of those beside them that came out better. Never a worse one: outside a
        fight nobody is hurt by what a player says."""
        out = {}
        for actor_id, some in beside.items():
            now = [play.b(x.id) for x in some]
            after, was = self._sheet_of(play, now), others[actor_id]
            if after.get("hp", 0) >= was.get("hp", 0) and after != was:
                out[actor_id] = after
        return out

    def _cast(
        self,
        new: Sheet,
        answer: dict[str, Any],
        others: dict[str, Sheet] | None = None,
        rng: Rng | None = None,
        *,
        aim: str = "",
        gift: Gift | None = None,
    ) -> tuple[Sheet, dict[str, Sheet], list[str]]:
        """A spell outside a fight: the caster's sheet, those of whoever it changed, and what was
        said. `others` are those it may reach; `aim` says it is for the caster first (`me`) or for
        someone who isn't there (`lost`). A `gift` is a spell from a thing or a god, not a slot."""
        sid, others = slug(str(answer.get("spell", ""))), others or {}
        if gift is None and sid not in ch.castable(new):
            raise ch.bad("spell", "a spell you know or have prepared")
        play, b = self._alone(new, rng or ch.dice_for(new))
        s = spell(sid)
        if s.target.get("self"):
            others, aim = {}, ""  # it is for its caster, whoever was named
        beside = self._beside(play, others)
        ritual = bool(answer.get("ritual")) and "Ritual" in table("spells")[sid]["casting_time"]
        level: int | None
        if gift is not None:
            level = gift.level
        else:
            want = max(s.level, int(answer.get("level") or 0))
            level = s.level if ritual else play.slot_for(b, sid, want)
            pact = level is not None and new.get("pact", 0) > 0 and ch.pact(new)[1] == level
            if level is None or (answer.get("level") and not ritual and level != want and not pact):
                raise ch.bad("level", "no spell slot left for that")
        price, stuff = (0, "") if gift else _materials(sid)
        if price and self.config.costly_materials and loot.purse(new) < price:
            have = loot.say_money(loot.purse(new))
            raise ch.bad("spell", f"{s.name} uses up {stuff}, and you have {have}")
        reached = {k: _neediest(some, revives(s)) for k, some in beside.items()}
        if revives(s) and not any(reached.values()):
            raise ch.bad("target", f"nobody {s.name} could bring back is here")
        told = not s.always or any(o["op"] == "story" for o in s.always)
        helps = not told and s.target.get("who") in ("ally", "any") and not s.save
        ids: list[str] = []
        on = {b.id: new, **{x.id: others[k] for k, x in reached.items() if x}}
        if helps:
            if aim == "lost":
                raise ch.bad("target", "they aren't within your reach")
            most = s.target.get("count") or 99
            most += s.scale.get("count", 0) * max(0, level - s.level)
            # for whoever was named; for the caster too when there is room, or nobody was
            up = [x.id for x in reached.values() if x]
            if others and not up and aim != "me":
                raise ch.bad("target", f"{s.name} can do nothing for them")
            mine = [b.id] if not up or aim == "me" or most > len(up) else []
            ids = ([*mine, *up] if aim == "me" else [*up, *mine])[:most]
        else:
            ids = [b.id]

        def has(sheet: Sheet) -> bool:
            return any(
                e.get("spell") == sid and e.get("level", 0) >= level
                for e in sheet.get("lasting", [])
            )

        if (helps or not others) and ids and all(has(on[x]) for x in ids):
            raise ch.bad("spell", f"{s.name} is on {'you' if ids == [b.id] else 'them'} already")
        ids = [x for x in ids if not has(on[x])]
        # everything that could refuse it has been asked: now it is paid for
        if gift is not None:
            if not gift.pay(play, b):
                return self._sheet_of(play, [b]), {}, list(play.log)
        elif not ritual:
            play.pay(b, sid, level)
        if helps:
            opts = {"choice": str(answer.get("choice", ""))}
            play.cast(b, sid, ids, level=level, free=True, opts=opts)
        elif others and (s.save or s.attack or not told):
            first = next((x for x in reached.values() if x), None)
            if first is None:
                raise ch.bad("target", f"{s.name} can do nothing to them")
            self._tell_on(play, b, sid, level, first)
        else:
            play.say(f"{b.id} casts {s.name}" + (" as a ritual" if ritual else ""))
        b.flags.pop("item", None)
        out = self._sheet_of(play, [b])
        if price and self.config.costly_materials:
            out["gold"], out["coppers"] = divmod(loot.purse(out) - price, 100)
            play.say(f"it uses up {stuff}")
        out["study"] = {k: n for k, n in out.get("study", {}).items() if n < ch.ANY}
        words = s.text if len(s.text) < 260 else s.text[:257].rsplit(" ", 1)[0] + "…"
        out["last_spell"] = {"name": s.name, "level": level, "text": words}
        return out, self._changed(play, beside, others), [*play.log, words]

    def _tell_on(self, play: fg.Play, b: Body, sid: str, level: int, t: Body) -> None:
        """A spell on someone who may not want it, with no fight on: they save, the story is told
        how it went, and their sheet stays as it was. One that hurts is an attack."""
        s = spell(sid)
        if s.attack or not s.save or any(o["op"] in HURTS for o in s.ops()):
            raise ch.bad("target", f"{s.name} on someone is an attack: that starts a fight")
        t.team = "them"
        play.say(f"{b.id} casts {s.name} on {t.id}")
        kinds = s.target.get("kinds")
        ok = bool(kinds and t.kind and t.kind not in kinds) or play.save(
            t, s.save["ability"], spell_numbers(b, sid)[0], "magic"
        )
        play.say(f"{t.id} {'resists it' if ok else 'is under it'}")

    def _drink(
        self,
        new: Sheet,
        name: str,
        others: dict[str, Sheet] | None = None,
        rng: Rng | None = None,
        *,
        aim: str = "",
        said: str = "",
    ) -> tuple[Sheet, dict[str, Sheet], list[str]]:
        if new["pack"].get(name, 0) <= 0 and name not in new["items"]:
            raise ch.bad("item", "you carry none")
        it = item(name)
        if it and it.spells and (it.category == "Scroll" or not it.one_use):
            asked = powers.spell_said(said, it.spells, it.name)
            if asked and asked not in it.spells:
                has = ", ".join(spell(x).name for x in it.spells)
                raise ch.bad("item", f"{it.name} casts {has}")
            if asked or not it.active:
                sid = asked or next(iter(it.spells))
                gift = self._from_item(new, name, it, sid, powers.level_said(said))
                return self._cast(new, {"spell": sid}, others, rng, aim=aim, gift=gift)
        return self._do(new, f"item:{name}", others or {}, rng, aim=aim)

    def _from_item(self, sheet: Sheet, name: str, it: Any, sid: str, want: int) -> Gift:
        """A spell out of a scroll, a wand or a staff with no fight on, and what it costs. It is
        never turned on whoever holds it: one that harms is told, as the same spell from a slot."""
        s = spell(sid)
        if it.category == "Scroll":
            own = ch.levels(sheet)
            lists = [c for c in own if c in ch.CASTING and sid in ch.spell_list(c, own[c])]

            def read(play: fg.Play, b: Body) -> bool:
                thief = not lists and "use-magic-device" in b.traits
                if not lists and not thief:
                    raise ch.bad("item", "that scroll is unreadable to you")
                b.sheet["pack"][name] -= 1
                play.say(f"{b.id} reads {it.name}")
                top = max((ch.known_spells(c, own[c])[2] for c in lists), default=1)
                ability = "arcana" if thief else ch.CASTING[lists[0]]
                if s.level > top and not play.check(b, ability, 10 + s.level):
                    play.say("the words come to nothing")
                    return False
                b.flags["item"] = [it.dc, it.to_hit]
                return True

            return Gift(s.level, read)
        base = it.levels.get(sid, s.level)
        level = want if it.most and base <= want < base + it.most else base
        cost = it.spells[sid] + level - base

        def spend(play: fg.Play, b: Body) -> bool:
            if not steps._holds(b, name):
                raise ch.bad("item", f"{it.name} works only for someone attuned to it")
            charges = b.sheet.setdefault("charges", {})
            left = charges.get(name, it.charges)
            if left < cost:
                raise ch.bad("item", f"{it.name} has {left} charges left, and that takes {cost}")
            if not steps._casts_now(play, b):
                raise ch.bad("item", "you can't cast a spell now, from a slot or from a thing")
            charges[name] = left - cost
            if it.dc or it.to_hit:
                b.flags["item"] = [it.dc, it.to_hit]
            return True

        return Gift(level, spend)

    def _feature(
        self, new: Sheet, key: str, others: dict[str, Sheet], rng: Rng, aim: str, said: str
    ) -> tuple[Sheet, dict[str, Sheet], list[str]]:
        """A feature of their own, with what was said of it: which spell, shape or slot."""
        data: dict[str, Any] = {}
        low = said.lower()
        if key in ("font-of-magic", "spell-to-points"):
            if re.search(r"\bslots?\b.*\b(?:in)?to\b.*\bpoints?\b", low):
                key = "spell-to-points"
            elif re.search(r"\bpoints?\b.*\b(?:in)?to\b.*\bslots?\b", low):
                key = "font-of-magic"
        if key in ("font-of-magic", "spell-to-points", "font-of-inspiration", "wild-resurgence"):
            if level := powers.level_said(said):
                data["level"] = level
        elif key == "wild-shape":
            shapes = {i: r["name"] for i, r in table("monsters").items()}
            beasts = {i: n for i, n in shapes.items() if table("monsters")[i]["type"] == "Beast"}
            # a shape they can't take is refused by name, when it is the one asked for
            asked = low.partition(" into ")[2]
            if form := powers.one_of(said, beasts) or powers.one_of(asked, shapes):
                data["form"] = form
        elif key == "divine-intervention":
            sid = powers.spell_said(said) or "mass-cure-wounds"
            fits = 0 < class_spells("cleric").get(sid, 0) <= 5 and spell(sid).cost != "reaction"
            if not fits:
                raise ch.bad("spell", f"{spell(sid).name} isn't a cleric spell of level 1 to 5")

            def pray(play: fg.Play, b: Body) -> bool:
                if not b.use_of(key):
                    raise ch.bad("spell", "that is spent until a long rest")
                b.spend(key)
                return True

            if key not in ch.resources(new):
                raise ch.bad("spell", "you can't use divine intervention now")
            gift = Gift(spell(sid).level, pray)
            return self._cast(new, {"spell": sid}, others, rng, aim=aim, gift=gift)
        return self._do(new, f"use:{key}", others, rng, aim=aim, data=data)

    def _do(
        self,
        new: Sheet,
        kind: str,
        others: dict[str, Sheet],
        rng: Rng | None = None,
        *,
        aim: str = "",
        data: dict[str, Any] | None = None,
    ) -> tuple[Sheet, dict[str, Sheet], list[str]]:
        """One of a turn's steps, taken with nobody to fight."""
        play, b = self._alone(new, rng or ch.dice_for(new))
        beside = self._beside(play, others)
        b = play.b(b.id)
        own = kind.startswith("use:") and steps.uses_now(play, b).get(kind[4:]) == "self"
        if aim == "lost" and not own:
            raise ch.bad("target", "they aren't within your reach")
        who = b.id
        if beside and aim != "me":
            first = _neediest(next(iter(beside.values())), False)
            if first is None:
                raise ch.bad("target", "that can do nothing for them")
            who = first.id
            if kind.startswith("item:") and (it := item(kind[5:])) and it.save:
                raise ch.bad("target", f"{it.name} is no kindness: that starts a fight")
        steps.step(play, b, kind, who, data or {})
        b = play.b(b.id)
        return self._sheet_of(play, [b]), self._changed(play, beside, others), play.log

    def _rest(self, req: CheckRequest) -> CheckResult:
        """A rest the player says they take: an hour, or the night and the day it costs (D-155)."""
        kind = powers.rest_said(req.context)
        long = kind == "long"
        sheet = copy.deepcopy(req.sheet)
        if not sheet.get("classes") or sheet.get("dead"):
            return CheckResult(outcome="failure", trace="there is no rest to be had")
        before = int(sheet["hp"])
        new = ch.long_rest(sheet) if long else ch.short_rest(sheet)
        what = (
            "a long rest: the night passes, and they wake with spells and strength back"
            if long
            else "a short rest: an hour passes"
        )
        return CheckResult(
            outcome="success",
            trace=f"{what}; hit points {before} to {new['hp']} of {ch.effective_max(new)}",
            detail={"rest": kind},
            sheet=new,
            days=int(long),
            player_view={"power": f"{kind.capitalize()} rest", "band": "done"},
        )

    def _power(self, req: CheckRequest, rng: Rng) -> CheckResult:
        """A spell, a thing or a feature named in words: it costs what it costs and does what it
        does, or says why it can't and costs nothing (D-153)."""
        sheet, said = copy.deepcopy(req.sheet), req.context
        got = powers.named(sheet, said) if sheet.get("classes") else None

        def no(why: str) -> CheckResult:
            name = got.name if got else said[:60]
            return CheckResult(
                outcome="failure",
                trace=f"{name or 'that'}: {why}. It does NOT happen, and nothing is spent",
                detail={"power": name},
                player_view={"power": name, "band": "failure", "says": why},
            )

        if got is None:
            return no("nothing they have goes by that name")
        if got.kind == "unknown":
            return no("they don't have that spell ready")
        if got.kind == "fight":
            return no("it is for a fight")
        aim = "" if not req.target or req.target in req.others else "lost"
        if req.actor and req.target == req.actor:
            aim = "me"
        try:
            if got.kind == "spell":
                answer = {"spell": got.id, "ritual": "ritual" in said.lower()}
                if level := powers.level_said(said):
                    answer["level"] = level
                new, others, log = self._cast(sheet, answer, req.others, rng, aim=aim)
            elif got.kind == "item":
                new, others, log = self._drink(sheet, got.id, req.others, rng, aim=aim, said=said)
            else:
                new, others, log = self._feature(sheet, got.id, req.others, rng, aim, said)
        except CharSpecError as exc:
            return no("; ".join(p.message for p in exc.problems))
        except fg.Refused as exc:
            return no(str(exc))
        if got.kind == "item" and item(got.id) and new["pack"].get(got.id) is not None:
            new["just_used"] = got.id
        made = [i for i, n in new["pack"].items() if n > req.sheet["pack"].get(i, 0)]
        if made:  # berries out of nothing: the telling will say so too
            new["just_made"] = made
        resisted = any("resists it" in x for x in log)
        return CheckResult(
            outcome="failure" if resisted else "success",
            trace=f"{got.name}: " + "; ".join(x.removeprefix("you ") for x in log),
            detail={"power": got.name},
            sheet=new if new != req.sheet else None,
            others=others,
            player_view={"power": got.name, "band": "resisted" if resisted else "done"},
        )

    # --- what a sheet says -----------------------------------------------------------------

    def sheet_reads(self, sheet: Sheet, holdings: Any = None) -> dict[str, Any]:
        if not sheet.get("classes"):
            row = _row(sheet)
            return (
                {"block": {"name": {"reads": row["name"]}, "ac": {"reads": str(row["ac"])}}}
                if row
                else {}
            )
        play, b = self._alone(sheet, Rng(0))
        a = scores(sheet)
        out: dict[str, Any] = {
            "abilities": {k: {"reads": f"{ch.mod(v):+d}"} for k, v in a.items()},
            "saves": {k: {"reads": f"{v:+d}"} for k, v in b.saves.items()},
            "skills": {k: {"reads": f"{v:+d}"} for k, v in b.skills.items()},
            "combat": {
                "ac": {"reads": str(play.ac(b))},
                "speed": {"reads": f"{play.speed(b)} feet"},
                "initiative": {"reads": f"{b.init_bonus:+d}"},
                "proficiency": {"reads": f"+{b.pb}"},
                "attacks": {"reads": str(attacks_of(b))},
            },
            "weapons": {},
        }
        for w in dict.fromkeys([*sheet["weapons"], "unarmed"]):
            act = weapon_act(b, w)
            hits = " and ".join(f"{o['dice']} {o['type']}" for o in act.hit)
            out["weapons"][w] = {"reads": f"{(act.attack or {})['bonus']:+d} to hit, {hits}"}
        if ch.castable(sheet):
            dc, bonus, _ = spell_numbers(b)
            out["combat"] |= {
                "spell_dc": {"reads": str(dc)},
                "spell_attack": {"reads": f"{bonus:+d}"},
            }
        return out

    def sheet_lines(self, sheet: Sheet) -> list[str]:
        if not sheet.get("classes"):
            row = _row(sheet)
            n = len(sheet.get("hps", [1]))
            return (
                [f"{f'{n} of them, each a' if n > 1 else 'A'} {row['name']}: {row['kind']}"]
                if row
                else []
            )
        own = ", ".join(f"level {n} {c}" for c, n in ch.levels(sheet).items())
        lineage = f" ({sheet['lineage'].replace('-', ' ')})" if sheet.get("lineage") else ""
        out = [
            f"A {sheet['species']}{lineage} {own}, once a {sheet['background']}",
            f"Hit points: {sheet['hp']} of {ch.effective_max(sheet)}"
            + (", dead" if sheet["dead"] else ""),
            f"Wields {_plain(sheet.get('wielded') or 'nothing')}, "
            f"wears {_plain(sheet.get('armor') or 'no armour')}",
        ]
        good = [s.replace("-", " ") for s in sheet["skills"]]
        out.append("Skilled at: " + ", ".join(good))
        if known := ch.castable(sheet):
            out += _spell_lines([table("spells")[s]["name"] for s in known])
            left = ", ".join(f"{n} of level {k}" for k, n in sheet["slots"].items() if n)
            pact_n, pact_level = sheet.get("pact", 0), ch.pact(sheet)[1]
            left = ", ".join(
                x for x in (left, f"{pact_n} pact (level {pact_level})" if pact_n else "") if x
            )
            out.append(f"Spell slots left: {left or 'none, so only cantrips'}")
        have = [
            *(_plain(w) for w in dict.fromkeys(sheet["weapons"])),
            *(i.name for x in sheet["items"] if (i := item(x))),
            *(
                f"{n} {i.name if (i := item(x)) else _plain(x)}"
                for x, n in sheet["pack"].items()
                if n
            ),
            *(f"{n} {x}" if n > 1 else x for x, n in sheet.get("things", {}).items()),
        ]
        out.append("Carries: " + (", ".join(have) or "nothing of note"))
        out.append(f"Has {loot.say_money(loot.purse(sheet))} in coin, and can't pay more")
        if sheet.get("lasting"):
            out.append("Under the effect of: " + ", ".join(e["name"] for e in sheet["lasting"]))
        if sheet.get("last_spell"):
            out.append(f"Last cast {sheet['last_spell']['name']}: {sheet['last_spell']['text']}")
        if sheet["exhaustion"]:
            out.append(f"Exhaustion: {sheet['exhaustion']} of 6")
        return out

    # --- checks ----------------------------------------------------------------------------

    def affordances(self) -> list[Affordance]:
        def a(id_: str, text: str, *cues: str, difficulty: str = "medium") -> Affordance:
            return Affordance(
                id=id_,
                stat=id_,
                difficulty=difficulty,
                trigger_categories=list(cues),
                description=text,
            )

        return [
            a("persuasion", "win someone over honestly and graciously", "change_disposition"),
            a("intimidation", "awe or threaten someone into something", "coerce"),
            a("deception", "tell a convincing lie, or wear a disguise well"),
            a("performance", "act, tell a story, play music or dance"),
            a("stealth", "escape notice by moving quietly and hiding", "stealth"),
            a("sleight-of-hand", "pick a pocket, conceal an object, do a trick, pick a lock"),
            a("acrobatics", "stay on your feet in a tricky spot, tumble"),
            a("athletics", "jump farther, climb, swim, break or force something", "danger"),
            a("perception", "notice something easy to miss", "search"),
            a("investigation", "find obscure information or work out how something works"),
            a("insight", "read someone's mood and intentions"),
            a("survival", "follow tracks, forage, find a trail, avoid natural hazards"),
            a("medicine", "diagnose an illness, or what killed the recently slain"),
            a("animal-handling", "calm or train an animal"),
            a("arcana", "recall lore about spells, magic items and planes"),
            a("history", "recall lore about events, people, nations and cultures"),
            a("nature", "recall lore about terrain, plants, animals and weather"),
            a("religion", "recall lore about gods, rites and holy symbols"),
            Affordance(
                id="endure",
                stat="con",
                difficulty="nuisance",
                description="hold out against poison, cold or pain that wears you down (a "
                "Constitution save). `context`: what it is",
            ),
            Affordance(
                id="endure-deadly",
                stat="con",
                difficulty="deadly",
                trigger_categories=["deadly_danger"],
                description="hold out against what could kill: a deadly poison, a killing cold, "
                "drowning (a Constitution save). `context`: what it is",
            ),
            Affordance(
                id="dodge-danger",
                stat="dex",
                difficulty="nuisance",
                description="get clear of a small trap, a short fall or a falling thing (a "
                "Dexterity saving throw). `context`: what it is",
            ),
            Affordance(
                id="dodge-danger-deadly",
                stat="dex",
                difficulty="deadly",
                trigger_categories=["deadly_danger"],
                description="get clear of what could kill: a deadly trap, a cave-in, a wall of "
                "fire, a great fall (a Dexterity saving throw). `context`: what it is",
            ),
            Affordance(
                id="resist-magic",
                stat="wis",
                difficulty="medium",
                description="keep your own mind (a Wisdom saving throw)",
            ),
            Affordance(
                id="use-power",
                stat="use-power",
                trigger_categories=["magic"],
                description="cast a spell, drink or give a potion, read a scroll, use a magic item "
                "or a class feature, outside a fight and not to hurt anyone. ALWAYS invoke it for "
                "these, even when nothing could go wrong: it pays what they cost. `context` is its "
                "name (and the slot level, or `ritual`, if said), `target` whoever it is for",
            ),
            Affordance(
                id="rest",
                stat="rest",
                trigger_categories=["rest"],
                description="sleep the night or make camp (a long rest), or stop for an hour (a "
                "short rest), somewhere safe enough to. ALWAYS invoke it when the player rests. "
                "`context`: `long` or `short`",
            ),
            Affordance(
                id="attack",
                stat="str",
                trigger_categories=["violence"],
                starts_encounter=True,
                description="attack someone, with a weapon or a spell: starts a fight",
            ),
        ]

    def resolve_check(self, req: CheckRequest, rng: Rng) -> CheckResult:
        if slug(req.stat) == "use-power":
            return self._power(req, rng)
        if slug(req.stat) == "rest":
            return self._rest(req)
        sheet = copy.deepcopy(req.sheet)
        before = copy.deepcopy(sheet)
        play, b = self._alone(sheet, rng)
        stat = slug(req.stat) or "athletics"
        danger = req.difficulty.lower()
        if b.hp <= 0 or b.dead:
            words = "dead" if b.dead else "unconscious, at 0 hit points"
            return CheckResult(
                outcome="failure", trace=f"can't try: {words}", detail={"stat": stat}
            )
        tier = sum(b.level >= n for n in (5, 11, 17))
        dc = (
            HARM[danger][tier][0]
            if danger in HARM
            else _DC.get(req.difficulty.lower().replace("_", " "), 15)
        )
        if m := re.fullmatch(r"(?:dc )?(\d+)", req.difficulty.lower()):
            dc = int(m[1])
        if req.modifiers.get("advantage"):
            play.lend(b, b, "Edge", [{"k": "adv", "on": "check"}, {"k": "adv", "on": "save"}], {})
        if req.modifiers.get("disadvantage"):
            play.lend(b, b, "Bane", [{"k": "dis", "on": "check"}, {"k": "dis", "on": "save"}], {})
        stat = _ALIAS.get(stat, stat)
        if stat in ch.ABILITIES:
            ok = play.save(b, stat, dc)
        else:
            ok = play.check(b, stat if stat in ch.SKILLS else "athletics", dc)
            if (
                not ok
                and b.sheet.get("classes")
                and b.sheet.get("inspiration")
                and play.wants(b, "inspiration")
            ):
                b.sheet["inspiration"] = False
                play.say("Heroic Inspiration: rolled again")
                ok = play.check(b, stat if stat in ch.SKILLS else "athletics", dc)
        b.effects = [e for e in b.effects if e.name not in ("Edge", "Bane")]
        if danger in HARM:
            self._harm(play, b, HARM[danger][tier][1], req.context, ok, halves=stat == "dex")
        view = play.rolls.get(b.owner, [{}])[-1]
        after = self._sheet_of(play, [b]) if b.sheet.get("classes") else None
        return CheckResult(
            outcome="success" if ok else "failure",
            trace="; ".join(play.log).replace("you ", ""),
            detail={"dc": dc, "stat": stat},
            sheet=after if after is not None and after != before else None,
            player_view=view or None,
        )

    def _harm(
        self, play: fg.Play, b: Body, dice: str, what: str, saved: bool, *, halves: bool
    ) -> None:
        """What a danger costs outside a fight, by the SRD's example traps: all of it, half for one
        who got clear, none for one who held out. It never kills (the owner's call, 2027-01-01): at
        0 hit points they lie senseless and come round later that day with 1."""
        if saved and not halves:
            return
        said = set(slug(what).split("-"))
        kind = next((k for k, words in HARM_KINDS.items() if said & words), "bludgeoning")
        total = play.roll(dice)
        play.hurt(b, [(total // 2 if saved else total, kind)], None)
        if b.hp <= 0 or b.dead:
            b.hp, b.dead, b.deaths, b.stable = 1, False, [0, 0], True
            play.say("they lie senseless, NOT dead, and come round later that day with 1 hit point")

    # --- fights ----------------------------------------------------------------------------

    def start_encounter(self, ctx: EncounterCtx, rng: Rng) -> EncounterState:
        return fg.build(ctx.encounter_id, ctx.combatants, rng, self.config)

    def current_actor(self, state: EncounterState) -> str | None:
        st = _fight(state)
        play = fg.Play.__new__(fg.Play)
        play.st = st
        if play.over() or _long(st):
            return None
        return st.bodies[st.order[st.turn]].owner

    def legal_actions(self, state: EncounterState, actor_id: str) -> list[ActionSpec]:
        play = fg.Play(_fight(state), Rng(0), copy=False)
        b = play.b(play.st.order[play.st.turn])
        if b.owner != actor_id or b.hp <= 0:
            return []
        return steps.legal(play, b)

    def turn_acts(self, state: EncounterState, actor_id: str) -> dict[str, int] | None:
        st = _fight(state)
        b = st.bodies[st.order[st.turn]]
        if b.owner != actor_id or b.hp <= 0:
            return None
        left = b.action + b.bonus
        return {"left": max(1, left), "of": max(2, left)}

    def npc_action(self, state: EncounterState, actor_id: str, rng: Rng) -> Action:
        play = fg.Play(_fight(state), Rng(0), copy=False)
        b = play.b(play.st.order[play.st.turn])
        foes = sorted(play.foes(b), key=lambda f: (play.gap(b, f), f.id))
        kind = "dying" if b.hp <= 0 else "turn"
        return Action(
            kind=kind,
            actor_id=actor_id,
            target_id=foes[0].owner if foes and b.hp > 0 else None,
            data={"auto": True},
        )

    def resolve_action(
        self, state: EncounterState, action: Action, rng: Rng
    ) -> tuple[EncounterState, list[Effect]]:
        play = fg.Play(_fight(state), rng)
        b = play.b(play.st.order[play.st.turn])
        ended = True
        play.st.steered = play.st.steered or not (action.data.get("auto") or b.hp <= 0)
        if b.hp <= 0:
            play.death_save(b)
            if b.up:  # a 20: up at the start of the turn, with the whole of it to take
                play.begin(b)
                ended = not b.is_pc
                if ended:
                    planner.turn(play, b)
        elif action.data.get("auto"):
            planner.turn(play, b)
        elif action.kind == "turn":
            if more := [str(k)[:40] for k in action.data if k not in ("steps", "auto")]:
                raise fg.Refused(f"a turn has `steps`, not {more[0]!r}")
            asked = action.data.get("steps")
            if asked is None:
                planner.turn(play, b)
            else:
                self._steps(play, b, asked)
                b = play.b(b.id)
        else:
            ended = steps.step(play, b, action.kind, action.target_id, dict(action.data)) or bool(
                action.data.get("end")
            )
            ended = ended or not play.can_act(b) or self._spent(play, b)
        if ended and not play.over():
            play.finish(b)
            if not play.over():
                play.advance()
        play.st.last = play.log[-40:]
        return play.st, self._effects(play, action, b)

    def _steps(self, play: fg.Play, b: Body, asked: Any) -> None:
        if not isinstance(asked, list) or len(asked) > 20:
            raise fg.Refused("`steps` is a list of at most 20")
        for i, s in enumerate(asked, 1):  # faults of form come out before any dice fall
            try:
                steps.well_formed(play, b, s)
            except fg.Refused as exc:
                kind = f" ({s['kind']})" if isinstance(s, dict) and "kind" in s else ""
                raise fg.Refused(f"step {i}{kind}: {exc}") from None
        for i, s in enumerate(asked, 1):
            b = play.b(b.id)
            if not play.can_act(b) or play.over():
                # said, or the narrator would tell it from the player's own words
                why = "the fight is over" if play.over() else "can act no more"
                for lost in asked[i - 1 :]:
                    if lost["kind"] != "end":
                        play.say(f"{b.id} never got to {lost['kind']}: {why}")
                return
            # a turn whose dice have fallen stands: refused, it would tell how they fell
            rolled = getattr(play.rng, "thrown", 0) > 0
            before = play.st.model_copy(deep=True) if rolled else None
            said = len(play.log), {k: len(v) for k, v in play.rolls.items()}
            try:
                if steps.step(play, b, s["kind"], s.get("target_id"), s.get("data") or {}):
                    return
            except fg.Refused as exc:
                if before is None and not getattr(play.rng, "thrown", 0):
                    raise fg.Refused(f"step {i} ({s['kind']}): {exc}") from None
                if before is None:  # its own dice gave it away: what it did up to here stands
                    play.say(f"{b.id} gets no further with {s['kind']}: {exc}")
                    continue
                play.st = before
                del play.log[said[0] :]
                play.rolls = {k: v[: said[1][k]] for k, v in play.rolls.items() if k in said[1]}
                play.shared = play.burst = None
                play.gentle = ""
                play.say(f"{b.id} can't {s['kind']} any more: {exc}")

    def _spent(self, play: fg.Play, b: Body) -> bool:
        """Nothing left worth asking about: the turn passes on by itself."""
        if b.action > 0 or b.flags.get("attacks_left") or b.flags.get("haste"):
            return False
        if play.left(b) >= 5:  # a move may come before or after anything else
            return False
        kinds = [a.kind for a in steps.legal(play, b)]
        return not any(
            k in ("offhand", "again", "move-spell") or k.startswith(("cast:", "use:", "item:"))
            for k in kinds
        )

    def _effects(self, play: fg.Play, action: Action, b: Body) -> list[Effect]:
        # what others rolled is in the trace: a `viewer` here would pass for the roll of whatever
        # that player last chose to do (`fight_checks`)
        out: list[Effect] = []
        mine = play.rolls.get(action.actor_id)
        strikes = [r["band"] for r in mine or [] if r["band"] in ("hit", "critical hit", "miss")]
        kind = (
            "critical hit"
            if "critical hit" in strikes
            else "hit"
            if "hit" in strikes
            else "miss"
            if strikes
            else action.kind
        )
        lead = next((r for r in mine or [] if r["band"] == kind), mine[0] if mine else None)
        out.append(
            Effect(
                kind=kind,
                actor_id=action.actor_id,
                trace="; ".join(play.log) or action.kind,
                player_view={**lead, "rolls": mine} if lead else None,
            )
        )
        return out

    def is_over(self, state: EncounterState) -> EncounterOutcome | None:
        play = fg.Play(_fight(state), Rng(0), copy=False)
        teams = play.teams_up()
        if len(teams) > 1 and not _long(play.st):
            return None
        groups: dict[str, list[Body]] = {}
        for b in play.st.bodies.values():
            if not b.summoner:
                groups.setdefault(b.owner, []).append(b)
        up = sorted(o for o, bs in groups.items() if any(b.up for b in bs))
        fled = sorted(o for o, bs in groups.items() if o not in up and any(b.fled for b in bs))
        return EncounterOutcome(
            winner_team=next(iter(teams)) if len(teams) == 1 else None,
            survivors=up,
            fled=fled,
            out_of_fight=sorted(o for o in groups if o not in up and o not in fled),
            detail={
                "rounds": play.st.round,
                "dead": sorted(o for o, bs in groups.items() if all(b.dead for b in bs)),
            },
        )

    def standing(self, state: EncounterState) -> list[str]:
        st = _fight(state)
        # one who is dying is still in it: there are death saves to make, and friends to help
        return sorted(
            {
                b.owner
                for b in st.bodies.values()
                if not b.summoner and b.here and not b.out and (b.hp > 0 or b.is_pc)
            }
        )

    def join_encounter(
        self, state: EncounterState, combatant: Combatant, rng: Rng
    ) -> EncounterState:
        play = fg.Play(_fight(state), rng)
        side = [b.pos for b in play.alive() if b.team == combatant.team]
        near = side[0] if side else (2, grid.HEIGHT // 2)
        for body in fg.bodies_for(combatant):
            body.pos = (-99, -99)
            play.st.bodies[body.id] = body
            body.pos = play.free_near(near, body)
            if body.dead:
                continue
            play.st.stood.append(body.id)
            roll = body.init = play.rng.d20() + body.init_bonus - 2 * body.exhaustion
            at = next(
                (
                    i
                    for i, o in enumerate(play.st.order)
                    if play.b(o).init < roll and i > play.st.turn
                ),
                len(play.st.order),
            )
            play.st.order.insert(at, body.id)
        return play.st

    def _sheet_of(self, play: fg.Play, bodies: list[Body]) -> Sheet:
        """The sheet one actor takes out of a fight."""
        b = bodies[0]
        if not b.sheet.get("classes"):
            row = table("monsters")[b.sheet.get("monster", "commoner")]
            change = b.sheet.get("change") or {}
            hps = [0 if x.dead else max(0, x.hp) for x in bodies]
            return {
                **monster_sheet(row["id"], len(hps), change),
                "hps": hps,
                "hp": max(hps),
                "uses": dict(b.uses),
                "dead": all(x.dead for x in bodies),
            }
        if b.form:
            play.revert(b)
        new = copy.deepcopy(b.sheet)
        lasting = [
            {
                k: v
                for k, v in e.model_dump().items()
                if k in ("name", "mods", "conditions", "rounds", "spell", "level")
            }
            for e in b.effects
            if e.rounds > 100 and not e.conc and e.name != "Rage"
        ]
        new.pop("max_lost", None)
        if lost := int(b.flags.get("max_lost", 0)):
            new["max_lost"] = lost
        new |= {
            "hp": min(max(0, b.hp), ch.effective_max({**new, "lasting": lasting})),
            "temp": b.temp,
            "exhaustion": b.exhaustion,
            "dead": b.dead,
            "lasting": lasting,
            "conditions": sorted(
                {
                    c
                    for e in b.effects
                    for c in e.conditions
                    if c in ("cursed", "petrified") or (c == "poisoned" and e.rounds > 100)
                }
            ),
        }
        return new

    def sheets(self, state: EncounterState) -> dict[str, Sheet]:
        play = fg.Play(_fight(state), Rng(0))
        groups: dict[str, list[Body]] = {}
        for b in play.st.bodies.values():
            if not b.summoner:
                groups.setdefault(b.owner, []).append(b)
        return {owner: self._sheet_of(play, bs) for owner, bs in groups.items()}

    def leave_encounter(self, state: EncounterState, actor_id: str) -> Sheet:
        sheet = self.sheets(state)[actor_id]
        if sheet.get("classes") and not sheet["dead"] and sheet["hp"] <= 0:
            sheet["hp"] = 1  # out of it, someone dying is steadied: leaving kills nobody
        return sheet

    def conclude_encounter(
        self, state: EncounterState, outcome: EncounterOutcome, pcs: frozenset[str]
    ) -> dict[str, Sheet]:
        st = _fight(state)
        final = self.sheets(st)
        teams = {b.owner: b.team for b in st.bodies.values() if not b.summoner}
        # a friend who fell beside a player's character is left wounded, as the engine records them,
        # not a body: a stat block has no death saves to say which (D-152)
        for actor_id in sorted(set(final) - pcs):
            friend = final[actor_id]
            if friend.get("monster") and teams[actor_id] in {teams[p] for p in pcs & set(final)}:
                friend["hps"] = [
                    1 if n <= 0 and b.id in st.stood else n
                    for n, b in zip(
                        friend["hps"],
                        [b for b in st.bodies.values() if b.owner == actor_id and not b.summoner],
                        strict=True,
                    )
                ]
                friend["hp"], friend["dead"] = max(friend["hps"]), not any(friend["hps"])
        xp: dict[str, int] = {}
        for b in st.bodies.values():
            if b.id not in st.stood:
                continue  # beaten before this began: no one's to win again
            if (b.dead or b.out) and b.sheet.get("monster") and not b.summoner:
                xp[b.team] = xp.get(b.team, 0) + int(
                    who.block(b.sheet["monster"], b.sheet.get("change"))["xp"]
                )
        for actor_id in sorted(pcs & set(final)):
            helped = any(b.up and b.team == teams[actor_id] for b in st.bodies.values())
            self._after(final[actor_id], helped or st.bodies[actor_id].stable,
                        st.bodies[actor_id].deaths)  # fmt: skip
            final[actor_id].pop("study", None)  # the time for choosing spells is over
            if final[actor_id]["dead"] or not final[actor_id].get("classes"):
                continue
            beaten = any(
                i in st.stood and b.team != teams[actor_id] and not b.up and not b.summoner
                for i, b in st.bodies.items()
            )
            won = beaten and teams[actor_id] == outcome.winner_team
            # a milestone is a fight that could have gone badly: a twentieth of what the SRD calls
            # a low-difficulty one for this level. Foes with a class have no XP to go by, and count
            level = ch.total_level(final[actor_id])
            faced = sum(n for team, n in xp.items() if team != teams[actor_id])
            classed = any(
                b.team != teams[actor_id] and b.sheet.get("classes") for b in st.bodies.values()
            )
            won = won and (classed or faced >= max(25, ch.LOW_XP[level - 1] / 20))
            sharing = max(1, len([p for p in pcs if teams.get(p) == teams[actor_id]]))
            gained = sum(n for team, n in xp.items() if team != teams[actor_id]) // sharing
            final[actor_id] = self.progression(
                final[actor_id], Award(data={"xp": gained, "wins": int(won)})
            )
        return final

    def _after(self, sheet: Sheet, steadied: bool, deaths: list[int]) -> None:
        """What becomes of someone left dying: Stable already or steadied by a friend, they come
        round; else the dice go on from where their death saves stood."""
        if not sheet.get("classes") or sheet["dead"] or sheet["hp"] > 0:
            return
        rng, (good, ill) = ch.dice_for(sheet), deaths
        while not steadied and good < 3 and ill < 3:
            roll = rng.d20()
            good += 3 if roll == 20 else roll >= 10
            ill += 2 if roll == 1 else roll < 10
        sheet["dead"] = ill >= 3 and good < 3
        sheet["hp"] = 0 if sheet["dead"] else 1  # a few hours later, awake

    def fight_view(self, state: EncounterState) -> dict[str, Any]:
        """The ground and who stands where: only what everyone at the table can see."""
        st = _fight(state)
        play = fg.Play(st, Rng(0), copy=False)
        now = st.bodies[st.order[st.turn]]
        people = []
        for b in st.bodies.values():
            if b.gone or b.fled or b.dead:
                continue
            if b.flags.get("hidden") and not b.is_pc:
                continue
            wounds = (
                "down"
                if b.hp <= 0
                else "bloodied"
                if b.hp * 2 <= b.max_hp
                else "hurt"
                if b.hp < b.max_hp
                else "unhurt"
            )
            # one of several of a kind is its actor's, and the story has a word for that ("bruiser",
            # not the "Guard" it is played by); something called up in the fight has its own name
            first = st.bodies.get(b.owner)
            one_of_them = first is not None and b.name == first.name and not b.summoner
            people.append(
                {
                    "id": b.id,
                    "actor": b.owner,
                    "name": "" if one_of_them else b.name,
                    "team": b.team,
                    "at": list(b.pos),
                    "size": grid.SIZE[b.size],
                    "wounds": wounds,
                    "conditions": sorted({c for e in b.effects for c in e.conditions}),
                    "flying": play.flying(b),
                    **({"hp": b.hp, "max_hp": b.max_hp, "temp": b.temp} if b.is_pc else {}),
                }
            )
        view = {
            "kind": "grid",
            "square_feet": 5,
            "width": grid.WIDTH,
            "height": grid.HEIGHT,
            "ground": st.ground,
            "round": st.round,
            "turn": now.id,
            "walls": [list(c) for c in st.walls],
            "difficult": [list(c) for c in st.rough],
            "people": people,
            "order": [i for i in st.order if any(p["id"] == i for p in people)],
            "areas": [
                {
                    "id": z.id,
                    "name": z.name,
                    "source": z.source,
                    "cells": [
                        list(c)
                        for c in (
                            z.cells
                            or sorted(
                                grid.area_cells(
                                    z.area,
                                    play.b(z.source).pos,
                                    play.b(z.source).pos,
                                    grid.SIZE[play.b(z.source).size],
                                )
                            )
                        )
                    ][:900],
                }
                for z in st.zones
            ],
        }
        if now.is_pc and now.hp > 0:
            view["you"] = {
                "id": now.id,
                "action": now.action > 0,
                "bonus_action": now.bonus > 0,
                "movement": play.left(now),
                "reach": [list(c) for c in play.reachable(now, play.left(now))][:420],
            }
        return view


_ANSWERS: dict[str, tuple[Any, str]] = {
    **dict.fromkeys(("ritual", "shield", "undo"), (bool, "true or false")),
    **dict.fromkeys(("hit_dice", "level"), (int, "a whole number from 0 to 20")),
    **dict.fromkeys(
        ("rest", "land", "wield", "armor", "add", "drop", "attune", "spell", "choice", "item",
         "target", "class", "feat", "style"),
        (str, "a word"),
    ),
    **dict.fromkeys(
        ("spells", "cantrips", "raises", "masteries", "metamagic", "invocations", "expertise",
         "arcana", "skills"),
        (list, "a list of ids"),
    ),
    "options": (dict, "a word for each feature"),
}  # fmt: skip


def _checked(choice_id: str, answer: Any) -> dict[str, Any]:
    """An answer with every part of the kind it should be; what isn't is refused by name."""
    if not isinstance(answer, dict):
        raise ch.bad("answer", "an object")
    if choice_id == "class":  # a whole spec, checked as one
        return answer
    if choice_id == "reactions":
        for k, v in answer.items():
            if k not in REACTIONS:
                raise ch.bad(str(k), f"one of {', '.join(REACTIONS)}")
            if not isinstance(v, bool) and not (k == "smite" and v in ("crit", "always")):
                raise ch.bad(k, "true or false" + (", crit or always" if k == "smite" else ""))
        return answer
    out = {}
    for k, v in answer.items():
        if v is None:
            continue
        if k not in _ANSWERS:
            raise ch.bad(str(k), "not part of this answer")
        kind, words = _ANSWERS[k]
        good = isinstance(v, kind) and (kind is bool or not isinstance(v, bool))
        if good and kind is int:
            good = 0 <= v <= 20
        elif good and kind in (list, dict):
            parts = v if kind is list else [*v, *v.values()]
            good = len(v) <= 60 and all(isinstance(x, str) for x in parts)
        if not good:
            raise ch.bad(k, words)
        out[k] = v
    return out


def _long(st: fg.Fight) -> bool:
    """A fight no one can win ends undecided, while the survivors can still be named: an automatic
    one is given 200 turns in all by the engine, and a crowd takes them fast."""
    return st.round > 100 or (not st.steered and st.taken >= 190)


def _armors(sheet: Sheet) -> list[str]:
    """The armour a character has, worn or not."""
    return list(sheet.get("armors", [sheet["armor"]] if sheet.get("armor") else []))


def _has_shield(sheet: Sheet) -> bool:
    """Whether a character has a shield, on the arm or not."""
    return bool(sheet.get("has_shield", sheet.get("shield")))


def _spell_lines(names: list[str]) -> list[str]:
    """Every spell by name, over a few lines a prompt will keep whole (300 letters each)."""
    rows, left = [""], list(names)
    while left:
        room = 270 - len(rows[-1])
        if len(left[0]) + 2 > room:
            if len(rows) == 4:
                break
            rows.append("")
            continue
        rows[-1] += (", " if rows[-1] else "") + left.pop(0)
    first = "Can cast, among others: " if left else "Can cast only: "
    return [(first if i == 0 else "Can cast too: ") + row for i, row in enumerate(rows)]


def _plain(slugged: str) -> str:
    return slugged.replace("-", " ")


def _fight(state: EncounterState) -> fg.Fight:
    return state if isinstance(state, fg.Fight) else fg.Fight.model_validate(state.model_dump())


__all__ = ["ATTRIBUTION", "CharSpecError", "Fifth", "SpecProblem"]
