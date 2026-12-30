"""Uro PbtA — the alien second ruleset (OQ-13, D-30). Pure, deterministic, no LLM (docs/06).

Structurally opposite to Uro Basic on every axis, to probe the port for leaked d20 assumptions:

    d20 (uro_basic)                    PbtA (uro_pbta)
    ------------------                 ------------------------------
    6 ability scores, mod=(s-10)//2    4 stats, the stat IS the modifier
    d20 + mod vs a DC                  2d6 + stat vs fixed 7/10 tiers
    binary success/failure             miss / PARTIAL (success-at-a-cost) / full
    hp + ac, damage dice               a 0-4 harm clock + narrative conditions
    initiative, rounds, attrition      a move-exchange, no initiative, no rounds
    attack/defend/flee                 moves (seize_by_force, persuade, …)
    advance by levelling (winning)     mark XP on a MISS (advance by failing)

If the generic port hosts this with no changes of its own, it earned "game-agnostic".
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

STATS: tuple[str, ...] = ("forceful", "clever", "quick", "steady")
_DEFAULT_STATS: dict[str, int] = {"forceful": 1, "clever": 1, "quick": 0, "steady": 0}
_HARM_MAX = 4  # the harm clock: at 4 you are out of the fight (not necessarily dead)
_EXPOSED = "Exposed"  # the standing cost a 7-9 in a conflict leaves on the mover


class PbtAConfig(BaseModel):
    """Uro PbtA's settings — a world's `[ruleset.config]` (D-62). The defaults are the rules as
    written; an unknown key is refused, never silently ignored."""

    model_config = ConfigDict(extra="forbid")

    xp_on_miss: int = Field(1, ge=0, le=100, description="XP a missed free-roam move marks")
    xp_on_conflict_miss: int = Field(
        1, ge=0, le=100, description="XP a PC's missed move in a fight marks"
    )
    xp_per_advance: int = Field(5, ge=1, le=100, description="XP that raises the weakest stat")
    stat_cap: int = Field(3, ge=-1, le=10, description="the highest a stat can go")


# What a threat hint (D-112) means here: a stat spread (capped by `stat_cap`). A spec's own wins.
def _seen(stat: str, dice: int, mod: int, total: int) -> dict[str, Any]:
    """The acting character's own roll in a fight, as its player may see it (D-118): the same
    keys a check's view has. The two dice are rolled as one sum here."""
    return {"stat": stat, "dice": [dice], "modifier": mod, "total": total}


_THREAT: dict[str, dict[str, int]] = {
    "harmless": {"forceful": -1, "clever": 0, "quick": 0, "steady": -1},
    "weak": {"forceful": 0, "clever": 0, "quick": 0, "steady": 0},
    "average": {},
    "strong": {"forceful": 2, "clever": 1, "quick": 1, "steady": 1},
    "deadly": {"forceful": 3, "clever": 2, "quick": 2, "steady": 2},
}


class StatSpread(BaseModel):
    """Any of the four stats, from -3 (named fields, D-112 review); the cap is the world's."""

    model_config = ConfigDict(extra="forbid")

    forceful: int | None = Field(default=None, ge=-3)
    clever: int | None = Field(default=None, ge=-3)
    quick: int | None = Field(default=None, ge=-3)
    steady: int | None = Field(default=None, ge=-3)


class Spec(BaseModel):
    """What Uro PbtA's `new_character` takes (D-112): any of its four stats (-3 to the cap), and a
    starting harm, conditions and XP. An unknown key is refused."""

    model_config = ConfigDict(extra="forbid")

    stats: StatSpread = Field(
        default_factory=lambda: StatSpread(), description="any of the four stats, from -3"
    )
    harm: int = Field(0, ge=0, le=_HARM_MAX - 1)
    conditions: list[str] = Field(default_factory=list)
    xp: int = Field(0, ge=0)


class Sheet(BaseModel):
    """Uro PbtA's OWN sheet — NO hp, NO ac. Harm is a 0-4 clock; setbacks are conditions; XP
    accrues from misses. The generic port holds only an opaque dict; this is what uro_pbta
    validates it into."""

    stats: dict[str, int]
    harm: int = 0
    conditions: list[str] = []
    xp: int = 0

    @property
    def in_fight(self) -> bool:
        return self.harm < _HARM_MAX


class _Fighter(BaseModel):
    actor_id: str
    team: str
    sheet: Sheet
    fled: bool = False  # got clear (D-114)

    @property
    def active(self) -> bool:
        return self.sheet.in_fight and not self.fled


class _Encounter(EncounterState):
    """Uro PbtA's private conflict state — an alternating move-exchange. NO initiative rolls and
    NO rounds (the two structural d20 features the port must not require): `order` is just the
    combatants as given, `turn_index` walks the still-standing ones."""

    fighters: dict[str, _Fighter]
    order: list[str]
    turn_index: int = 0
    misses: dict[str, int] = Field(default_factory=dict)  # actor → moves missed (XP at the end)


class UroPbtA:
    id = "uro-pbta"
    version = "0"
    api_version = RULESET_API_VERSION

    def __init__(self, config: dict[str, Any] | None = None) -> None:
        self.config = PbtAConfig.model_validate(config or {})

    def threat_scale(self) -> ThreatScale:
        """The five fight words (D-116); `_THREAT` says what each means here."""
        return FIVE_WORDS

    def sheet_lines(self, sheet: SheetDict) -> list[str]:
        """The character for the narrator (D-144)."""
        s = Sheet.model_validate(sheet)
        lines = [f"Harm: {s.harm} of {_HARM_MAX}", *best_and_worst(s.stats)]
        return [*lines, "Conditions: " + ", ".join(s.conditions)] if s.conditions else lines

    def sheet_schema(self) -> dict[str, Any]:
        return Sheet.model_json_schema()

    def config_schema(self) -> dict[str, Any]:
        return PbtAConfig.model_json_schema()

    def spec_schema(self) -> dict[str, Any]:
        return Spec.model_json_schema()

    # --- character model ---

    def new_character(self, spec: CharSpec, rng: Rng) -> SheetDict:
        d = Spec.model_validate(spec.data)
        chosen = d.stats.model_dump(exclude_none=True)
        over = [k for k, v in chosen.items() if v > self.config.stat_cap]
        if over:
            raise CharSpecError(
                [
                    SpecProblem(loc=["stats", k], message=f"at most {self.config.stat_cap} here")
                    for k in over
                ]
            )
        hinted = {k: min(v, self.config.stat_cap) for k, v in _THREAT.get(spec.threat, {}).items()}
        stats = {**_DEFAULT_STATS, **hinted, **chosen}
        return Sheet(stats=stats, harm=d.harm, conditions=list(d.conditions), xp=d.xp).model_dump()

    def progression(self, sheet: SheetDict, award: Award) -> SheetDict:
        s = Sheet.model_validate(sheet)
        xp = s.xp + int(award.data.get("xp", 0))
        stats = dict(s.stats)
        # Advance by FAILING: every _XP_PER_ADVANCE marks, bump the lowest stat (deterministic:
        # lowest value, then name), capped at _STAT_CAP. This is the anti-d20 progression axis.
        # Advances are counted arithmetically and stop once the weakest stat is at the cap — never a
        # loop per XP, and never LOWERING a stat that started above a low cap (review).
        cfg = self.config
        advances, xp = divmod(xp, cfg.xp_per_advance)
        for _ in range(advances):
            low = min(stats, key=lambda k: (stats[k], k))
            if stats[low] >= cfg.stat_cap:
                break
            stats[low] += 1
        return s.model_copy(update={"xp": xp, "stats": stats}).model_dump()

    # --- moves (free-roam checks) ---

    def affordances(self) -> list[Affordance]:
        return [
            Affordance(
                id="read_the_situation",
                stat="quick",
                trigger_categories=["search"],
                description="size up a charged moment",
            ),
            Affordance(
                id="persuade",
                stat="clever",
                trigger_categories=["change_disposition"],
                description="talk someone around with leverage",
            ),
            Affordance(
                id="keep_cool",
                stat="steady",
                trigger_categories=["coerce"],
                description="hold steady under pressure",
            ),
            Affordance(  # physical risk (the live run found no move for it)
                id="act_under_pressure",
                stat="quick",
                trigger_categories=["danger"],
                description="push through physical danger — climb, dodge, race, or ride it out",
            ),
            Affordance(
                id="seize_by_force",
                stat="forceful",
                trigger_categories=["violence"],
                starts_encounter=True,
                description="take something by force — starts a conflict",
            ),
        ]

    def resolve_check(self, req: CheckRequest, rng: Rng) -> CheckResult:
        sheet = Sheet.model_validate(req.sheet)
        stat = req.stat or "steady"
        mod = sheet.stats.get(stat, 0)
        dice = rng.roll(2, 6)  # 2d6 — no DC, no advantage; the tiers are fixed and self-scaling
        total = dice + mod
        outcome = "miss" if total <= 6 else "partial" if total <= 9 else "full"
        label = {"miss": "miss", "partial": "partial (success at a cost)", "full": "full success"}[
            outcome
        ]
        trace = f"{stat} move: 2d6 ({dice}) {mod:+d} = {total} → {label}"
        # Advance by FAILING (docs/06): a miss marks XP, through this ruleset's own progression
        # (which also spends a full track on the weakest stat).
        xp = self.config.xp_on_miss if outcome == "miss" else 0
        after = self.progression(req.sheet, Award(data={"xp": xp})) if xp else None
        if after is not None:
            trace += " (marks XP)"
        return CheckResult(
            outcome=outcome,
            trace=trace,
            detail={"dice": dice, "stat": mod, "total": total},
            sheet=after,
            player_view={
                "stat": stat,
                "dice": [dice],
                "modifier": mod,
                "total": total,
                "band": label,
            },
        )

    # --- conflict (the move-exchange; no initiative, no rounds) ---

    def start_encounter(self, ctx: EncounterCtx, rng: Rng) -> EncounterState:
        # No initiative roll (the point): order is the combatants as handed in (aggressor first).
        fighters = {
            c.actor_id: _Fighter(
                actor_id=c.actor_id, team=c.team, sheet=Sheet.model_validate(c.sheet)
            )
            for c in ctx.combatants
        }
        order = [c.actor_id for c in ctx.combatants]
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
        """A latecomer (D-114) takes the last place in the exchange."""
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
        st = _as_enc(state)
        me = st.fighters[actor_id]
        foes = sorted(a for a, f in st.fighters.items() if f.team != me.team and f.active)
        specs: list[ActionSpec] = []
        if foes:
            specs.append(ActionSpec(kind="seize_by_force", targets=foes))
        specs.append(ActionSpec(kind="keep_cool"))
        if foes:
            specs.append(ActionSpec(kind="get_clear"))
        return specs

    def npc_action(self, state: EncounterState, actor_id: str, rng: Rng) -> Action:
        st = _as_enc(state)
        me = st.fighters[actor_id]
        foes = sorted(a for a, f in st.fighters.items() if f.team != me.team and f.active)
        if not foes:
            return Action(kind="keep_cool", actor_id=actor_id)
        # Press the foe closest to going out (most harm, then name) — deterministic.
        target = max(foes, key=lambda a: (st.fighters[a].sheet.harm, a))
        return Action(kind="seize_by_force", actor_id=actor_id, target_id=target)

    def resolve_action(
        self, state: EncounterState, action: Action, rng: Rng
    ) -> tuple[EncounterState, list[Effect]]:
        st = _as_enc(state)
        fighters = {k: v.model_copy(deep=True) for k, v in st.fighters.items()}
        misses = dict(st.misses)
        effects: list[Effect] = []
        actor = fighters[action.actor_id]

        if action.kind == "seize_by_force" and action.target_id is not None:
            target = fighters[action.target_id]
            mod = actor.sheet.stats.get("forceful", 0)
            dice = rng.roll(2, 6)
            total = dice + mod
            seen = _seen("forceful", dice, mod, total)
            if total >= 10:  # full: hit hard, pay nothing
                target.sheet.harm = min(_HARM_MAX, target.sheet.harm + 2)
                effects.append(
                    Effect(
                        kind="full",
                        actor_id=target.actor_id,
                        payload={"harm": 2, "source": actor.actor_id},
                        trace=f"seize 2d6({dice}){mod:+d}={total} → full: 2 harm",
                        player_view={**seen, "band": "full"},
                    )
                )
            elif total >= 7:  # PARTIAL: you succeed AND take a cost — the d20-inexpressible band
                target.sheet.harm = min(_HARM_MAX, target.sheet.harm + 1)
                if _EXPOSED not in actor.sheet.conditions:
                    actor.sheet.conditions.append(_EXPOSED)
                effects.append(
                    Effect(
                        kind="partial",
                        actor_id=target.actor_id,
                        payload={
                            "harm": 1,
                            "cost_condition": _EXPOSED,
                            "cost_actor": actor.actor_id,
                        },
                        trace=f"seize {total}: partial — 1 harm, you are {_EXPOSED}",
                        player_view={**seen, "band": "partial"},
                    )
                )
            else:  # miss: the foe makes a hard move against you
                actor.sheet.harm = min(_HARM_MAX, actor.sheet.harm + 2)
                misses[actor.actor_id] = misses.get(actor.actor_id, 0) + 1
                effects.append(
                    Effect(
                        kind="miss",
                        actor_id=actor.actor_id,
                        payload={"harm": 2},
                        trace=f"seize 2d6({dice}){mod:+d}={total} → miss: take 2 harm",
                        player_view={**seen, "band": "miss"},
                    )
                )
        elif action.kind == "keep_cool":  # D-114: steady yourself — shake off being Exposed
            if _EXPOSED in actor.sheet.conditions:
                actor.sheet.conditions.remove(_EXPOSED)
                effects.append(
                    Effect(
                        kind="steadied",
                        actor_id=actor.actor_id,
                        trace=f"keeps cool: no longer {_EXPOSED}",
                    )
                )
        elif action.kind == "get_clear":  # D-114: leave the fight, clean, at a cost, or not at all
            mod = actor.sheet.stats.get("quick", 0)
            dice = rng.roll(2, 6)
            total = dice + mod
            seen = _seen("quick", dice, mod, total)
            if total >= 7:
                actor.fled = True
                cost = 0 if total >= 10 else 1
                actor.sheet.harm = min(_HARM_MAX, actor.sheet.harm + cost)
                effects.append(
                    Effect(
                        kind="fled",
                        actor_id=actor.actor_id,
                        payload={"harm": cost},
                        trace=f"get clear 2d6({dice}){mod:+d}={total} → away"
                        + (", taking 1 harm on the way" if cost else ""),
                        player_view={**seen, "band": "away"},
                    )
                )
            else:
                actor.sheet.harm = min(_HARM_MAX, actor.sheet.harm + 1)
                effects.append(
                    Effect(
                        kind="caught",
                        actor_id=actor.actor_id,
                        payload={"harm": 1},
                        trace=f"get clear 2d6({dice}){mod:+d}={total} → cut off: take 1 harm",
                        player_view={**seen, "band": "cut off"},
                    )
                )

        advanced = self._advance_turn(
            st.model_copy(update={"fighters": fighters, "misses": misses})
        )
        return advanced, effects

    def conclude_encounter(
        self, state: EncounterState, outcome: EncounterOutcome, pcs: frozenset[str]
    ) -> dict[str, SheetDict]:
        """Advance by failing (D-63): each PC marks `xp_on_conflict_miss` per move it missed in
        the fight, through this ruleset's own progression."""
        final = self.sheets(state)
        misses = _as_enc(state).misses
        for actor_id in sorted(pcs & set(misses)):
            xp = misses[actor_id] * self.config.xp_on_conflict_miss
            if xp:
                final[actor_id] = self.progression(final[actor_id], Award(data={"xp": xp}))
        return final

    def downtime(self, sheet: SheetDict, days: int) -> SheetDict | None:
        return None  # Uro PbtA has no downtime rule: harm heals in the fiction, not by the clock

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

    def _advance_turn(self, st: _Encounter) -> _Encounter:
        if self.is_over(st) is not None:
            return st
        n = len(st.order)
        idx = st.turn_index
        for _ in range(n):
            idx = (idx + 1) % n
            if st.fighters[st.order[idx]].active:
                break
        return st.model_copy(update={"turn_index": idx})


def _as_enc(state: EncounterState) -> _Encounter:
    return state if isinstance(state, _Encounter) else _Encounter.model_validate(state.model_dump())
