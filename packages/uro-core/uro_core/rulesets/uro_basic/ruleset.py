"""Built-in "Uro Basic" ruleset — a minimal, original d20-flavored system (docs/06, D-10).

Concrete impl: the core ring imports the ruleset PORT (`rulesets.base`), never this module
(import-linter, docs/14). Deterministic throughout — every roll comes from the injected `Rng`,
so encounters replay identically. Small on purpose: enough to exercise every port
method (checks, initiative, attacks, damage, death, progression), not a full RPG.

D-30 note: ALL d20 vocabulary lives here, not in the port — the six ability scores, the
(score-10)//2 modifier, hp/ac, the DC scale, initiative/rounds, weapon-damage tiers, and
advance-by-levelling. The generic port knows none of it; `uro_pbta` is the structurally
different sibling that proves the port stayed clean (OQ-13).
"""

from __future__ import annotations

from typing import Any

from pydantic import BaseModel, ConfigDict, Field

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
    Combatant,
    Effect,
    EncounterCtx,
    EncounterOutcome,
    EncounterState,
    SpecProblem,
    ThreatScale,
    best_and_worst,
)
from uro_core.rulesets.base import Sheet as SheetDict
from uro_core.rulesets.five_words import FIVE_WORDS
from uro_core.rulesets.rng import Rng

ABILITIES: tuple[str, ...] = ("STR", "DEX", "CON", "INT", "WIS", "CHA")
_DIFFICULTY_DC: dict[str, int] = {"easy": 10, "medium": 15, "hard": 20}
_DEFAULT_DC = 15
_DEFAULT_ABILITIES: dict[str, int] = {
    "STR": 12,
    "DEX": 12,
    "CON": 12,
    "INT": 10,
    "WIS": 10,
    "CHA": 10,
}
_WEAPON_DIE: dict[int, int] = {1: 6, 2: 8, 3: 10}  # weapon_tier → damage die faces
_GUARD_AC = 2  # what `defend` adds to AC until the defender's next turn


class BasicConfig(BaseModel):
    """Uro Basic's settings — a world's `[ruleset.config]` (D-62). The defaults are the rules as
    written; an unknown key is refused, never silently ignored."""

    model_config = ConfigDict(extra="forbid")

    max_level: int = Field(5, ge=1, le=20, description="the level ceiling")
    levels_per_win: int = Field(1, ge=0, le=20, description="levels a PC gains for winning a fight")
    heal_on_level: bool = Field(True, description="a level-up restores full hit points")
    ability_choice_on_level: bool = Field(
        False,
        description="each level gained leaves the player a choice: an ability score to raise by 1",
    )


# What a threat hint (D-112) means here: a level and the abilities it changes, and a weapon tier.
# A spec's own values win over these.
_THREAT: dict[str, tuple[int, dict[str, int], int]] = {
    "harmless": (1, {"STR": 8, "DEX": 10, "CON": 8}, 1),
    "weak": (1, {"STR": 10, "CON": 10}, 1),
    "average": (1, {}, 1),
    "strong": (3, {"STR": 14, "CON": 14}, 2),
    "deadly": (5, {"STR": 16, "DEX": 14, "CON": 16}, 3),
}


def _score() -> Any:
    return Field(default=None, ge=1, le=20)


class AbilityScores(BaseModel):
    """Any of the six scores, 1-20 each (named fields, so a form and a strict structured-output
    schema can see them, D-112 review)."""

    model_config = ConfigDict(extra="forbid")

    STR: int | None = _score()
    DEX: int | None = _score()
    CON: int | None = _score()
    INT: int | None = _score()
    WIS: int | None = _score()
    CHA: int | None = _score()


class Spec(BaseModel):
    """What Uro Basic's `new_character` takes (D-112): any of a level, ability scores and a weapon
    tier; the rest is defaulted. A score is 1-20; an unknown key is refused."""

    model_config = ConfigDict(extra="forbid")

    level: int | None = Field(default=None, ge=1, le=20, description="the starting level")
    abilities: AbilityScores = Field(
        default_factory=AbilityScores, description="scores (1-20) for any of the six abilities"
    )
    weapon_tier: int | None = Field(default=None, ge=1, le=3, description="1 → d6, 2 → d8, 3 → d10")


class Sheet(BaseModel):
    """Uro Basic's OWN character sheet (a d20 shape — abilities + hp/ac). The generic port holds
    only an opaque dict; this is the concrete model uro_basic validates it into and back out of."""

    abilities: dict[str, int]
    max_hp: int
    hp: int
    ac: int
    level: int = 1
    proficiency: int = 2
    weapon_tier: int = 1  # damage-die tier: 1→d6, 2→d8, 3→d10
    # abilities the player may still raise (`ability_choice_on_level`, D-113): a pending choice
    ability_points: int = 0

    def modifier(self, ability: str) -> int:
        return (self.abilities.get(ability, 10) - 10) // 2

    @property
    def conscious(self) -> bool:
        return self.hp > 0


class _Fighter(BaseModel):
    """A combatant inside uro_basic's private encounter state — a TYPED sheet + initiative."""

    actor_id: str
    team: str
    sheet: Sheet
    initiative: int = 0
    fled: bool = False  # got away (D-114): out of the turn order, unharmed by what follows
    guard: bool = False  # defending: harder to hit until its own next turn

    @property
    def active(self) -> bool:
        return self.sheet.conscious and not self.fled


class _Encounter(EncounterState):
    """Uro Basic's private encounter state: d20 initiative order + rounds (the port's
    EncounterState is opaque; these fields live only here)."""

    fighters: dict[str, _Fighter]
    order: list[str]
    turn_index: int = 0
    round: int = 1


def _hp_for_level(con_mod: int, level: int) -> int:
    """Base 8+CON at L1, then (5+CON) per level after. Never below 1."""
    return max(1, (8 + con_mod) + (level - 1) * (5 + con_mod))


def _damage_die(weapon_tier: int) -> int:
    return _WEAPON_DIE.get(weapon_tier, _WEAPON_DIE[max(_WEAPON_DIE)])


class UroBasic:
    id = "uro-basic"
    version = "0"
    api_version = RULESET_API_VERSION

    def __init__(self, config: dict[str, Any] | None = None) -> None:
        self.config = BasicConfig.model_validate(config or {})

    def threat_scale(self) -> ThreatScale:
        """The five fight words (D-116); `_THREAT` says what each means here."""
        return FIVE_WORDS

    def sheet_lines(self, sheet: SheetDict) -> list[str]:
        """The character for the narrator (D-144)."""
        s = Sheet.model_validate(sheet)
        return [f"Hit points: {s.hp} of {s.max_hp}", *best_and_worst(s.abilities)]

    def sheet_schema(self) -> dict[str, Any]:
        return Sheet.model_json_schema()

    def config_schema(self) -> dict[str, Any]:
        return BasicConfig.model_json_schema()

    def spec_schema(self) -> dict[str, Any]:
        return Spec.model_json_schema()

    # --- character model ---

    def new_character(self, spec: CharSpec, rng: Rng) -> SheetDict:
        # Uro Basic is a level 1-5 system by default (docs/06); clamp here so a high-level spec
        # can't mint an off-spec sheet — the ceiling is Uro Basic's rule, NOT the port's (OQ-13).
        d = Spec.model_validate(spec.data)
        t_level, t_abilities, t_tier = _THREAT.get(spec.threat, (1, {}, 1))
        if d.level is not None and d.level > self.config.max_level:
            raise CharSpecError(
                [SpecProblem(loc=["level"], message=f"at most {self.config.max_level} here")]
            )
        level = d.level if d.level is not None else min(self.config.max_level, t_level)
        abilities = {
            **_DEFAULT_ABILITIES,
            **t_abilities,
            **d.abilities.model_dump(exclude_none=True),
        }
        con_mod = (abilities.get("CON", 10) - 10) // 2
        dex_mod = (abilities.get("DEX", 10) - 10) // 2
        max_hp = _hp_for_level(con_mod, level)
        return Sheet(
            abilities=abilities,
            max_hp=max_hp,
            hp=max_hp,
            ac=10 + dex_mod,
            level=level,
            proficiency=2,  # flat across levels 1-5 (docs/06)
            weapon_tier=d.weapon_tier if d.weapon_tier is not None else t_tier,
        ).model_dump()

    def progression(self, sheet: SheetDict, award: Award) -> SheetDict:
        s = Sheet.model_validate(sheet)
        new_level = min(self.config.max_level, s.level + int(award.data.get("levels", 0)))
        max_hp = _hp_for_level(s.modifier("CON"), new_level)
        # Only an ACTUAL level-up restores to full HP (if the game says so); a no-op or capped award
        # must not heal (just re-clamp current HP under the possibly-changed max).
        levelled = new_level > s.level and self.config.heal_on_level
        hp = max_hp if levelled else min(s.hp, max_hp)
        points = s.ability_points + (
            new_level - s.level if self.config.ability_choice_on_level else 0
        )
        return s.model_copy(
            update={"level": new_level, "max_hp": max_hp, "hp": hp, "ability_points": points}
        ).model_dump()

    # --- choices left for the player (D-113, optional on the port) ---

    def pending_choices(self, sheet: SheetDict) -> list[Choice]:
        s = Sheet.model_validate(sheet)
        if s.ability_points <= 0:
            return []
        raisable = [a for a in ABILITIES if s.abilities.get(a, 10) < 20]
        return (
            [
                Choice(
                    id="raise-ability",
                    prompt=f"Raise one ability score by 1 ({s.ability_points} to spend)",
                    options=[{"ability": a, "score": s.abilities.get(a, 10)} for a in raisable],
                )
            ]
            if raisable
            else []
        )

    def answer_choice(self, sheet: SheetDict, choice_id: str, answer: dict[str, Any]) -> SheetDict:
        s = Sheet.model_validate(sheet)
        ability = answer.get("ability")
        if ability not in ABILITIES or s.abilities.get(ability, 10) >= 20:
            raise CharSpecError(
                [SpecProblem(loc=["ability"], message="an ability below 20, by its short name")]
            )
        abilities = {**s.abilities, ability: s.abilities.get(ability, 10) + 1}
        raised = s.model_copy(
            update={"abilities": abilities, "ability_points": s.ability_points - 1}
        )
        max_hp = _hp_for_level(raised.modifier("CON"), raised.level)
        hp = min(raised.hp + max(0, max_hp - s.max_hp), max_hp)  # a tougher body heals the gain
        return raised.model_copy(update={"max_hp": max_hp, "hp": hp}).model_dump()

    # --- free-roam checks ---

    def affordances(self) -> list[Affordance]:
        return [
            Affordance(
                id="persuade",
                stat="CHA",
                trigger_categories=["change_disposition"],
                description="talk someone toward your intent",
            ),
            Affordance(
                id="intimidate",
                stat="CHA",
                trigger_categories=["coerce"],
                description="frighten someone into compliance",
            ),
            Affordance(
                id="sneak",
                stat="DEX",
                trigger_categories=["stealth"],
                description="move or act unseen",
            ),
            Affordance(
                id="perceive",
                stat="WIS",
                difficulty="easy",
                trigger_categories=["search"],
                description="notice what is hidden",
            ),
            Affordance(  # physical risk: without it, a climb or a forced lock went unrolled (live)
                id="athletics",
                stat="STR",
                trigger_categories=["danger"],
                description="climb, swim, force a door or lock, or endure a physical danger",
            ),
            Affordance(
                id="attack",
                stat="STR",
                trigger_categories=["violence"],
                starts_encounter=True,
                description="strike at someone — starts an encounter",
            ),
        ]

    def resolve_check(self, req: CheckRequest, rng: Rng) -> CheckResult:
        sheet = Sheet.model_validate(req.sheet)
        ability = req.stat or "STR"
        dc = _DIFFICULTY_DC.get(req.difficulty, _DEFAULT_DC)
        advantage = bool(req.modifiers.get("advantage"))
        disadvantage = bool(req.modifiers.get("disadvantage"))
        if advantage and not disadvantage:
            roll = max(rng.d20(), rng.d20())
        elif disadvantage and not advantage:
            roll = min(rng.d20(), rng.d20())
        else:
            roll = rng.d20()
        modifier = sheet.modifier(ability)
        total = roll + modifier
        success = total >= dc
        trace = (
            f"{ability} check: d20 ({roll}) {modifier:+d} = {total} vs DC {dc} "
            f"→ {'success' if success else 'failure'}"
        )
        return CheckResult(
            outcome="success" if success else "failure",
            trace=trace,
            detail={"roll": roll, "modifier": modifier, "total": total, "dc": dc},
            # the actor's own roll and the difficulty they faced: nothing of anyone else's
            player_view={
                "stat": ability,
                "dice": [roll],
                "modifier": modifier,
                "total": total,
                "against": dc,
                "band": "success" if success else "failure",
            },
        )

    # --- encounter mode ---

    def start_encounter(self, ctx: EncounterCtx, rng: Rng) -> EncounterState:
        fighters: dict[str, _Fighter] = {}
        # Roll initiative in a STABLE order (by actor_id) so the seed alone fixes the rolls; each
        # ruleset owns its combatants' sheets (validated from the port's opaque dict).
        for c in sorted(ctx.combatants, key=lambda c: c.actor_id):
            sheet = Sheet.model_validate(c.sheet)
            init = rng.d20() + sheet.modifier("DEX")
            fighters[c.actor_id] = _Fighter(
                actor_id=c.actor_id, team=c.team, sheet=sheet, initiative=init
            )
        order = sorted(fighters, key=lambda a: (-fighters[a].initiative, a))
        # Seat the first turn on a conscious combatant (mirrors _advance_turn); one who enters
        # already downed never gets to act. Fallback 0 only in the degenerate all-downed case.
        turn_index = next((i for i, a in enumerate(order) if fighters[a].active), 0)
        return _Encounter(
            encounter_id=ctx.encounter_id, fighters=fighters, order=order, turn_index=turn_index
        )

    def current_actor(self, state: EncounterState) -> str | None:
        st = _as_enc(state)
        if self.is_over(st) is not None:
            return None
        return st.order[st.turn_index]

    def join_encounter(
        self, state: EncounterState, combatant: Combatant, rng: Rng
    ) -> EncounterState:
        """A latecomer (D-114) rolls initiative (kept on record) and acts last in the order."""
        sheet = Sheet.model_validate(combatant.sheet)
        st = _as_enc(state).model_copy(deep=True)
        st.fighters[combatant.actor_id] = _Fighter(
            actor_id=combatant.actor_id,
            team=combatant.team,
            sheet=sheet,
            initiative=rng.d20() + sheet.modifier("DEX"),
        )
        st.order.append(combatant.actor_id)  # acts last this round, whatever it rolled
        return st

    def standing(self, state: EncounterState) -> list[str]:
        return sorted(a for a, f in _as_enc(state).fighters.items() if f.active)

    def sheets(self, state: EncounterState) -> dict[str, SheetDict]:
        return {a: f.sheet.model_dump() for a, f in _as_enc(state).fighters.items()}

    def legal_actions(self, state: EncounterState, actor_id: str) -> list[ActionSpec]:
        st = _as_enc(state)
        me = st.fighters[actor_id]
        foes = sorted(a for a, f in st.fighters.items() if f.team != me.team and f.active)
        specs: list[ActionSpec] = []
        if foes:
            specs.append(ActionSpec(kind="attack", targets=foes))
        specs.append(ActionSpec(kind="defend"))
        specs.append(ActionSpec(kind="flee"))
        return specs

    def npc_action(self, state: EncounterState, actor_id: str, rng: Rng) -> Action:
        st = _as_enc(state)
        me = st.fighters[actor_id]
        foes = sorted(a for a, f in st.fighters.items() if f.team != me.team and f.active)
        if not foes:
            return Action(kind="defend", actor_id=actor_id)
        # Deterministic focus-fire: the weakest conscious foe (lowest hp, then actor_id).
        target = min(foes, key=lambda a: (st.fighters[a].sheet.hp, a))
        return Action(kind="attack", actor_id=actor_id, target_id=target)

    def resolve_action(
        self, state: EncounterState, action: Action, rng: Rng
    ) -> tuple[EncounterState, list[Effect]]:
        st = _as_enc(state)
        fighters = {k: v.model_copy(deep=True) for k, v in st.fighters.items()}
        effects: list[Effect] = []
        actor = fighters[action.actor_id]
        actor.guard = False  # a guard lasts until the defender's own next turn

        if action.kind == "attack" and action.target_id is not None:
            target = fighters[action.target_id]
            die = rng.d20()
            bonus = actor.sheet.modifier("STR") + actor.sheet.proficiency
            atk = die + bonus
            ac = target.sheet.ac + (_GUARD_AC if target.guard else 0)

            def seen(band: str) -> dict[str, Any]:  # the attacker's own roll (D-118)
                return {
                    "dice": [die],
                    "modifier": bonus,
                    "total": atk,
                    "against": ac,
                    "band": band,
                }

            if atk >= ac:
                dmg = max(
                    1, rng.die(_damage_die(actor.sheet.weapon_tier)) + actor.sheet.modifier("STR")
                )
                target.sheet.hp = max(0, target.sheet.hp - dmg)
                effects.append(
                    Effect(
                        kind="hit",
                        actor_id=target.actor_id,
                        payload={"amount": dmg, "source": actor.actor_id},
                        trace=f"attack {atk} vs AC {ac} → hit for {dmg}",
                        player_view=seen("hit"),
                    )
                )
                if not target.sheet.conscious:
                    effects.append(
                        Effect(
                            kind="down",
                            actor_id=target.actor_id,
                            payload={"source": actor.actor_id},
                            trace="struck down",
                        )
                    )
            else:
                effects.append(
                    Effect(
                        kind="miss",
                        actor_id=target.actor_id,
                        payload={"source": actor.actor_id},
                        trace=f"attack {atk} vs AC {ac} → miss",
                        player_view=seen("miss"),
                    )
                )
        elif action.kind == "defend":  # D-114: +2 AC until this fighter's next turn
            actor.guard = True
            effects.append(
                Effect(kind="guard", actor_id=actor.actor_id, trace=f"on guard (+{_GUARD_AC} AC)")
            )
        elif action.kind == "flee":  # D-114: outrun the quickest foe still standing, or stay
            foes = [f for f in fighters.values() if f.team != actor.team and f.active]
            bar = 10 + max((f.sheet.modifier("DEX") for f in foes), default=0)
            run = rng.d20() + actor.sheet.modifier("DEX")
            if run >= bar:
                actor.fled = True
                effects.append(
                    Effect(
                        kind="fled", actor_id=actor.actor_id, trace=f"flee {run} vs {bar} → away"
                    )
                )
            else:
                effects.append(
                    Effect(
                        kind="caught",
                        actor_id=actor.actor_id,
                        trace=f"flee {run} vs {bar} → cut off",
                    )
                )

        advanced = self._advance_turn(st.model_copy(update={"fighters": fighters}))
        return advanced, effects

    def is_over(self, state: EncounterState) -> EncounterOutcome | None:
        st = _as_enc(state)
        live_teams = {f.team for f in st.fighters.values() if f.active}
        if len(live_teams) > 1:
            return None
        survivors = sorted(a for a, f in st.fighters.items() if f.active)
        out = sorted(a for a, f in st.fighters.items() if not f.sheet.conscious)
        winner = next(iter(live_teams)) if live_teams else None
        fled = sorted(a for a, f in st.fighters.items() if f.fled)
        return EncounterOutcome(
            winner_team=winner, survivors=survivors, out_of_fight=out, fled=fled
        )

    def conclude_encounter(
        self, state: EncounterState, outcome: EncounterOutcome, pcs: frozenset[str]
    ) -> dict[str, SheetDict]:
        """Advance by winning (D-63): a PC still standing on the winning side gains
        `levels_per_win`."""
        final = self.sheets(state)
        st = _as_enc(state)
        award = Award(data={"levels": self.config.levels_per_win})
        for actor_id in sorted(pcs & set(outcome.survivors)):
            if award.data["levels"] and st.fighters[actor_id].team == outcome.winner_team:
                final[actor_id] = self.progression(final[actor_id], award)
        return final

    def downtime(self, sheet: SheetDict, days: int) -> SheetDict | None:
        return None  # Uro Basic has no downtime rule

    def _advance_turn(self, st: _Encounter) -> _Encounter:
        """Advance to the next conscious combatant; wrap → next round. If the encounter is
        already decided, mark it over instead of advancing."""
        if self.is_over(st) is not None:
            return st
        n = len(st.order)
        idx, rnd = st.turn_index, st.round
        for _ in range(n):
            idx += 1
            if idx >= n:
                idx, rnd = 0, rnd + 1
            if st.fighters[st.order[idx]].active:
                break
        return st.model_copy(update={"turn_index": idx, "round": rnd})


def _as_enc(state: EncounterState) -> _Encounter:
    """Narrow the opaque port state back to uro_basic's own encounter type."""
    return state if isinstance(state, _Encounter) else _Encounter.model_validate(state.model_dump())
