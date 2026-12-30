"""Uro Pool — the third built-in ruleset: an ORIGINAL d6 dice-pool system. Pure, deterministic, no
LLM (docs/06). Like Uro PbtA (D-30), it exists to keep the ruleset port honest — this time on the
axes neither earlier ruleset touches:

    uro_basic (d20)            uro_pbta (2d6)              uro_pool (d6 pool)
    -----------------          ------------------------    --------------------------------------
    d20 + mod vs a DC          2d6 + stat vs fixed 7/10    roll TRAIT-many d6; difficulty sets the
                                                           TARGET each die must reach; count marks
    pass / fail                miss / partial / full       fail / success / TRIUMPH (3+ marks)
    —                          a partial costs you         a failed roll is PUSHED once — rerolled
                                                           at +1 strain, a standing resource
    hp countdown               a 0-4 harm clock            WOUNDS shrink every pool: harm degrades
                                                           what you can do, not a hit-point bar
    initiative order           alternating moves           SIMULTANEOUS exchanges: everyone commits,
                                                           then the round resolves at once (two
                                                           fighters can wound each other)
    levels from winning        XP from failing             MILESTONES from surviving encounters

A push costs strain wherever it happens: a free-roam CHECK returns the strained sheet
(`CheckResult.sheet`, committed by the engine), and in an ENCOUNTER the strain persists via the
final SheetUpdated.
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

TRAITS: tuple[str, ...] = ("might", "wits", "nerve")
_DEFAULT_TRAITS: dict[str, int] = {"might": 2, "wits": 2, "nerve": 2}
_WOUNDS_DOWN = 3  # at 3 wounds you are out of the fight
_TARGETS: dict[str, int] = {"easy": 3, "": 4, "normal": 4, "hard": 5, "dire": 6}
_STRIKE_TARGET = 4  # attack and defence dice both mark on 4+
_MAX_WOUNDS_PER_STRIKE = 2


class PoolConfig(BaseModel):
    """Uro Pool's settings — a world's `[ruleset.config]` (D-62). The defaults are the rules as
    written; an unknown key is refused, never silently ignored."""

    model_config = ConfigDict(extra="forbid")

    push_strain: int = Field(1, ge=0, le=100, description="strain a push costs")
    strain_limit: int = Field(
        5, ge=0, le=1000, description="at this much strain you can no longer push"
    )
    triumph_marks: int = Field(3, ge=1, le=100, description="marks for a triumph")
    milestones_per_advance: int = Field(
        3, ge=1, le=100, description="milestones per added trait die"
    )
    trait_cap: int = Field(5, ge=1, le=100, description="the most dice a trait can reach")
    milestones_per_fight: int = Field(
        1, ge=0, le=100, description="milestones a PC earns for surviving"
    )
    rest_days: int = Field(
        1, ge=0, le=36500, description="days of downtime that clear strain (0: downtime never does)"
    )


# What a threat hint (D-112) means here: trait dice (capped by `trait_cap`). A spec's own wins.
_THREAT: dict[str, dict[str, int]] = {
    "harmless": {"might": 1, "wits": 1, "nerve": 1},
    "weak": {"might": 1, "wits": 2, "nerve": 1},
    "average": {},
    "strong": {"might": 3, "wits": 3, "nerve": 2},
    "deadly": {"might": 4, "wits": 4, "nerve": 3},
}


class TraitDice(BaseModel):
    """Dice for any of the three traits, from 1 (named fields, D-112 review); the cap is the
    world's."""

    model_config = ConfigDict(extra="forbid")

    might: int | None = Field(default=None, ge=1)
    wits: int | None = Field(default=None, ge=1)
    nerve: int | None = Field(default=None, ge=1)


class Spec(BaseModel):
    """What Uro Pool's `new_character` takes (D-112): any of its three traits (1 die to the cap),
    and starting wounds, strain and milestones. An unknown key is refused."""

    model_config = ConfigDict(extra="forbid")

    traits: TraitDice = Field(
        default_factory=lambda: TraitDice(), description="dice for any of the three traits, from 1"
    )
    wounds: int = Field(0, ge=0, le=_WOUNDS_DOWN - 1)
    strain: int = Field(0, ge=0)
    milestones: int = Field(0, ge=0)


class Sheet(BaseModel):
    """Uro Pool's OWN sheet — no hp, no harm clock. Traits are dice counts; wounds shrink every
    pool; strain is the toll of pushing; milestones accrue from surviving encounters."""

    traits: dict[str, int]
    wounds: int = 0
    strain: int = 0
    milestones: int = 0

    def pool(self, trait: str) -> int:
        """Dice rolled for `trait`: its rating minus wounds, never below one die."""
        return max(1, self.traits.get(trait, 1) - self.wounds)

    @property
    def in_fight(self) -> bool:
        return self.wounds < _WOUNDS_DOWN


class _Fighter(BaseModel):
    actor_id: str
    team: str
    sheet: Sheet
    fled: bool = False  # withdrew (D-114)

    @property
    def active(self) -> bool:
        return self.sheet.in_fight and not self.fled


class _Encounter(EncounterState):
    """Uro Pool's private exchange state. Every standing fighter COMMITS an action each round
    (`current_actor` walks those who haven't); the round resolves only when the last one commits —
    so most actions produce no effects, and the runner must not assume one effect per action."""

    fighters: dict[str, _Fighter]
    order: list[str]
    committed: dict[str, Action] = Field(default_factory=dict)
    round: int = 1


def _marks(dice: list[int], target: int) -> int:
    return sum(1 for d in dice if d >= target)


def _roll_pool(
    sheet: Sheet, trait: str, target: int, rng: Rng, cfg: PoolConfig
) -> tuple[list[int], bool]:
    """Roll `trait`'s pool; on zero marks, PUSH once (reroll it all) if strain allows. Returns the
    dice that count and whether a push happened (the caller charges the strain)."""
    dice = [rng.die(6) for _ in range(sheet.pool(trait))]
    if _marks(dice, target) == 0 and sheet.strain < cfg.strain_limit:
        return [rng.die(6) for _ in range(sheet.pool(trait))], True
    return dice, False


class UroPool:
    id = "uro-pool"
    version = "0"
    api_version = RULESET_API_VERSION

    def __init__(self, config: dict[str, Any] | None = None) -> None:
        self.config = PoolConfig.model_validate(config or {})

    def threat_scale(self) -> ThreatScale:
        """The five fight words (D-116); `_THREAT` says what each means here."""
        return FIVE_WORDS

    def sheet_lines(self, sheet: SheetDict) -> list[str]:
        """The character for the narrator (D-144)."""
        s = Sheet.model_validate(sheet)
        return [f"Wounds: {s.wounds}", f"Strain: {s.strain}", *best_and_worst(s.traits)]

    def sheet_schema(self) -> dict[str, Any]:
        return Sheet.model_json_schema()

    def config_schema(self) -> dict[str, Any]:
        return PoolConfig.model_json_schema()

    def spec_schema(self) -> dict[str, Any]:
        return Spec.model_json_schema()

    # --- character model ---

    def new_character(self, spec: CharSpec, rng: Rng) -> SheetDict:
        d = Spec.model_validate(spec.data)
        chosen = d.traits.model_dump(exclude_none=True)
        over = [k for k, v in chosen.items() if v > self.config.trait_cap]
        if over:
            raise CharSpecError(
                [
                    SpecProblem(loc=["traits", k], message=f"at most {self.config.trait_cap} here")
                    for k in over
                ]
            )
        cap = self.config.trait_cap
        hinted = {k: min(v, cap) for k, v in _THREAT.get(spec.threat, {}).items()}
        return Sheet(
            traits={**_DEFAULT_TRAITS, **hinted, **chosen},
            wounds=d.wounds,
            strain=d.strain,
            milestones=d.milestones,
        ).model_dump()

    def progression(self, sheet: SheetDict, award: Award) -> SheetDict:
        s = Sheet.model_validate(sheet)
        milestones = s.milestones + int(award.data.get("milestone", 0))
        traits = dict(s.traits)
        # Every `milestones_per_advance` survived encounters adds a die to the weakest trait
        # (deterministic: lowest rating, then name), capped at `trait_cap`.
        # Advances are counted arithmetically and stop once the weakest trait is at the cap — never
        # a loop per milestone, and never LOWERING a trait that started above a low cap (review).
        cfg = self.config
        advances, milestones = divmod(milestones, cfg.milestones_per_advance)
        for _ in range(advances):
            low = min(traits, key=lambda k: (traits[k], k))
            if traits[low] >= cfg.trait_cap:
                break
            traits[low] += 1
        strain = 0 if award.data.get("rest") else s.strain  # rest clears the toll of pushing
        return s.model_copy(
            update={"milestones": milestones, "traits": traits, "strain": strain}
        ).model_dump()

    # --- free-roam checks ---

    def affordances(self) -> list[Affordance]:
        return [
            Affordance(
                id="investigate",
                difficulty="hard",
                stat="wits",
                trigger_categories=["search"],
                description="search for what's hidden or wrong",
            ),
            Affordance(
                id="talk_down",
                difficulty="normal",
                stat="nerve",
                trigger_categories=["change_disposition"],
                description="steady someone and change their mind",
            ),
            Affordance(
                id="hold_firm",
                difficulty="easy",
                stat="nerve",
                trigger_categories=["coerce"],
                description="refuse to yield under pressure",
            ),
            Affordance(  # physical risk: rowing through surf went unrolled without it (live)
                id="endure",
                difficulty="normal",
                stat="might",
                trigger_categories=["danger"],
                description="row, climb, haul, or weather a physical danger",
            ),
            Affordance(
                id="strike",
                stat="might",
                trigger_categories=["violence"],
                starts_encounter=True,
                description="lash out — starts an exchange",
            ),
        ]

    def resolve_check(self, req: CheckRequest, rng: Rng) -> CheckResult:
        sheet = Sheet.model_validate(req.sheet)
        trait = req.stat or "nerve"
        target = _TARGETS.get(req.difficulty, _TARGETS[""])
        cfg = self.config
        dice, pushed = _roll_pool(sheet, trait, target, rng, cfg)
        marks = _marks(dice, target)
        outcome = "fail" if marks == 0 else "triumph" if marks >= cfg.triumph_marks else "success"
        push_note = f" (pushed: +{cfg.push_strain} strain)" if pushed else ""
        trace = f"{trait} pool {sorted(dice)} vs {target}+ → {marks} mark(s): {outcome}{push_note}"
        # The push's toll is real: the strain lands on the sheet (and so limits the next push)
        strained = {"strain": sheet.strain + cfg.push_strain}
        after = (
            sheet.model_copy(update=strained).model_dump() if pushed and cfg.push_strain else None
        )
        return CheckResult(
            outcome=outcome,
            trace=trace,
            detail={"dice": dice, "target": target, "marks": marks, "pushed": pushed},
            sheet=after,
            player_view={
                "stat": trait,
                "dice": sorted(dice),
                "against": target,
                "marks": marks,
                "pushed": pushed,
                "band": outcome,
            },
        )

    # --- encounters: simultaneous exchanges ---

    def start_encounter(self, ctx: EncounterCtx, rng: Rng) -> EncounterState:
        fighters = {
            c.actor_id: _Fighter(
                actor_id=c.actor_id, team=c.team, sheet=Sheet.model_validate(c.sheet)
            )
            for c in ctx.combatants
        }
        return _Encounter(
            encounter_id=ctx.encounter_id,
            fighters=fighters,
            order=[c.actor_id for c in ctx.combatants],
        )

    def current_actor(self, state: EncounterState) -> str | None:
        st = _as_enc(state)
        if self.is_over(st) is not None:
            return None
        return next((a for a in st.order if st.fighters[a].active and a not in st.committed), None)

    def join_encounter(
        self, state: EncounterState, combatant: Combatant, rng: Rng
    ) -> EncounterState:
        """A latecomer (D-114) commits in the round under way, after the others."""
        st = _as_enc(state).model_copy(deep=True)
        st.fighters[combatant.actor_id] = _Fighter(
            actor_id=combatant.actor_id,
            team=combatant.team,
            sheet=Sheet.model_validate(combatant.sheet),
        )
        st.order.append(combatant.actor_id)
        return st

    def standing(self, state: EncounterState) -> list[str]:
        return sorted(a for a, f in _as_enc(state).fighters.items() if f.active)

    def sheets(self, state: EncounterState) -> dict[str, SheetDict]:
        return {a: f.sheet.model_dump() for a, f in _as_enc(state).fighters.items()}

    def legal_actions(self, state: EncounterState, actor_id: str) -> list[ActionSpec]:
        foes = _foes(_as_enc(state), actor_id)
        specs = [ActionSpec(kind="strike", targets=foes)] if foes else []
        leave = [ActionSpec(kind="withdraw")] if foes else []  # D-114
        return [*specs, ActionSpec(kind="brace"), *leave]

    def npc_action(self, state: EncounterState, actor_id: str, rng: Rng) -> Action:
        st = _as_enc(state)
        foes = _foes(st, actor_id)
        if not foes:
            return Action(kind="brace", actor_id=actor_id)
        # Press the foe nearest to going down (most wounds, then name) — deterministic.
        target = max(foes, key=lambda a: (st.fighters[a].sheet.wounds, a))
        return Action(kind="strike", actor_id=actor_id, target_id=target)

    def resolve_action(
        self, state: EncounterState, action: Action, rng: Rng
    ) -> tuple[EncounterState, list[Effect]]:
        st = _as_enc(state)
        committed = {**st.committed, action.actor_id: action}
        standing = [a for a in st.order if st.fighters[a].active]
        if any(a not in committed for a in standing):  # the round isn't closed yet — no effects
            return st.model_copy(update={"committed": committed}), []
        return self._resolve_round(st, committed, rng)

    def _resolve_round(
        self, st: _Encounter, committed: dict[str, Action], rng: Rng
    ) -> tuple[EncounterState, list[Effect]]:
        """Resolve every committed strike against the fighters AS THEY STOOD at the round's start,
        then apply all wounds at once — two fighters can wound each other in one exchange."""
        fighters = {k: v.model_copy(deep=True) for k, v in st.fighters.items()}
        wounds: dict[str, int] = {}
        effects: list[Effect] = []
        braced = {a for a, act in committed.items() if act.kind == "brace"}
        for attacker_id in st.order:  # strikers in commit order — deterministic dice order
            act = committed.get(attacker_id)
            if act is None or act.kind != "strike" or act.target_id not in st.fighters:
                continue
            attacker, target = st.fighters[attacker_id].sheet, st.fighters[act.target_id].sheet
            att, pushed = _roll_pool(attacker, "might", _STRIKE_TARGET, rng, self.config)
            if pushed:
                fighters[attacker_id].sheet.strain += self.config.push_strain
            defence = target.pool("nerve") + (1 if act.target_id in braced else 0)
            dfn = [rng.die(6) for _ in range(defence)]
            net = _marks(att, _STRIKE_TARGET) - _marks(dfn, _STRIKE_TARGET)
            dealt = max(0, min(_MAX_WOUNDS_PER_STRIKE, net))
            wounds[act.target_id] = wounds.get(act.target_id, 0) + dealt
            push_note = ", pushed" if pushed else ""
            effects.append(
                Effect(
                    kind="wound" if dealt else "parried",
                    actor_id=act.target_id,
                    payload={"wounds": dealt, "source": attacker_id, "pushed": pushed},
                    trace=f"round {st.round}: {attacker_id} strikes {act.target_id} "
                    f"{sorted(att)} vs {sorted(dfn)}{push_note} → {dealt} wound(s)",
                    # the striker's own pool (D-119); the round resolves at once, so say whose
                    player_view={
                        "stat": "might",
                        "dice": sorted(att),
                        "against": _STRIKE_TARGET,
                        "marks": _marks(att, _STRIKE_TARGET),
                        "pushed": pushed,
                        "band": "wound" if dealt else "parried",
                    },
                    viewer=attacker_id,
                )
            )
        for actor_id, dealt in wounds.items():  # simultaneous: applied only after every roll
            sheet = fighters[actor_id].sheet
            sheet.wounds = min(_WOUNDS_DOWN, sheet.wounds + dealt)
        # Withdrawing (D-114) resolves with the round: the strikes aimed at you still land, then a
        # wits pool decides whether you got away. Rolled in commit order, after every strike.
        for actor_id in st.order:
            act = committed.get(actor_id)
            if act is None or act.kind != "withdraw" or not fighters[actor_id].sheet.in_fight:
                continue
            dice = [rng.die(6) for _ in range(st.fighters[actor_id].sheet.pool("wits"))]
            away = _marks(dice, _STRIKE_TARGET) > 0
            fighters[actor_id].fled = away
            effects.append(
                Effect(
                    kind="fled" if away else "caught",
                    actor_id=actor_id,
                    trace=f"round {st.round}: {actor_id} withdraws {sorted(dice)} → "
                    + ("away" if away else "cut off"),
                    player_view={
                        "stat": "wits",
                        "dice": sorted(dice),
                        "against": _STRIKE_TARGET,
                        "marks": _marks(dice, _STRIKE_TARGET),
                        "band": "away" if away else "cut off",
                    },
                    viewer=actor_id,
                )
            )
        nxt = st.model_copy(update={"fighters": fighters, "committed": {}, "round": st.round + 1})
        return nxt, effects

    def conclude_encounter(
        self, state: EncounterState, outcome: EncounterOutcome, pcs: frozenset[str]
    ) -> dict[str, SheetDict]:
        """Milestones from surviving (D-63): each PC still standing earns `milestones_per_fight`,
        through this ruleset's own progression (which adds a die at the threshold)."""
        final = self.sheets(state)
        award = Award(data={"milestone": self.config.milestones_per_fight})
        for actor_id in sorted(pcs & set(outcome.survivors)):
            if award.data["milestone"]:
                final[actor_id] = self.progression(final[actor_id], award)
        return final

    def downtime(self, sheet: SheetDict, days: int) -> SheetDict | None:
        """Rest (D-63): `rest_days` of downtime clear the strain of pushing."""
        s = Sheet.model_validate(sheet)
        if not self.config.rest_days or days < self.config.rest_days or s.strain == 0:
            return None
        return self.progression(sheet, Award(data={"rest": True}))

    def is_over(self, state: EncounterState) -> EncounterOutcome | None:
        st = _as_enc(state)
        live_teams = {f.team for f in st.fighters.values() if f.active}
        if len(live_teams) > 1:
            return None
        survivors = sorted(a for a, f in st.fighters.items() if f.active)
        out = sorted(a for a, f in st.fighters.items() if not f.sheet.in_fight)
        winner = next(iter(live_teams)) if live_teams else None
        fled = sorted(a for a, f in st.fighters.items() if f.fled)
        return EncounterOutcome(
            winner_team=winner, survivors=survivors, out_of_fight=out, fled=fled
        )


def _foes(st: _Encounter, actor_id: str) -> list[str]:
    me = st.fighters[actor_id]
    return sorted(a for a, f in st.fighters.items() if f.team != me.team and f.active)


def _as_enc(state: EncounterState) -> _Encounter:
    return state if isinstance(state, _Encounter) else _Encounter.model_validate(state.model_dump())
