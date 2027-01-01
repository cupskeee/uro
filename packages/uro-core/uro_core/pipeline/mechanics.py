"""The mechanics gate (docs/05 stage [3], 06). Deterministic — no LLM.

Given a validated `BeatPlan`, resolve each free-roam affordance the planner invoked into a
`CheckResult` via the bound ruleset, using the acting actor's OPAQUE character sheet and the
beat's seeded `Rng`. The gate is game-agnostic: it hands the ruleset the affordance's stat +
difficulty hint + the raw sheet dict and lets `resolve_check` own all resolution (the ruleset
decides DC-vs-2d6, binary-vs-graded). Each result's `trace` feeds the narrator; a check that
changed its actor's sheet (a push's strain, XP on a miss) returns the new sheet, which the gate
threads into that actor's next check and hands back for the engine to commit as `SheetUpdated`
(D-61). What the narration says happened beyond that becomes canon only through the extractor.
Encounter-starting affordances are detected here but resolved by the encounter loop (docs/06,
D-29), not as a single check.
"""

from __future__ import annotations

from typing import Any

from pydantic import BaseModel, Field

from uro_core.pipeline.plan import BeatPlan, PlanMechanic
from uro_core.rulesets.base import CheckRequest, CheckResult, Holding, Ruleset
from uro_core.rulesets.rng import Rng


class ResolvedCheck(BaseModel):
    actor_id: str
    affordance: str
    result: CheckResult
    # what the game handed this check (D-130); empty when it handed nothing
    modifiers: dict[str, Any] = Field(default_factory=dict)
    context: str = ""  # what the plan says was being done

    @property
    def told(self) -> str:
        """The trace as the narrator gets it: with what was being tried (D-159). Live, it was
        handed "persuasion 19 vs 15: success" alone and told a refusal."""
        tried = " ".join(self.context.split())[:_TRIED_LEN].strip()
        if not tried or tried.casefold() in self.result.trace.casefold():
            return self.result.trace
        return f"{self.result.trace} (what was tried: {tried})"


_TRIED_LEN = 200
_MOD_KEYS, _MOD_KEY_LEN, _MOD_TEXT_LEN = 16, 40, 80


def check_modifiers(raw: Any) -> dict[str, Any]:
    """A game's modifiers for the acting character's checks (D-130), fenced: a flat object of at
    most 16 short string keys whose values are a boolean, a number or a short string. The engine
    reads none of it; the bound ruleset does (`CheckRequest.modifiers`). Raises ValueError with
    the reason, so a caller refuses the turn instead of running it without them."""
    if raw is None:
        return {}
    if not isinstance(raw, dict):
        raise ValueError("modifiers must be an object")
    if len(raw) > _MOD_KEYS:
        raise ValueError(f"modifiers: at most {_MOD_KEYS} keys")
    for key, value in raw.items():
        if not isinstance(key, str) or not key or len(key) > _MOD_KEY_LEN:
            raise ValueError(f"modifiers: a key is 1 to {_MOD_KEY_LEN} characters of text")
        if isinstance(value, str):
            if len(value) > _MOD_TEXT_LEN:
                raise ValueError(f"modifiers.{key}: at most {_MOD_TEXT_LEN} characters")
        elif not isinstance(value, bool | int | float):
            raise ValueError(f"modifiers.{key}: a boolean, a number or a short string")
    return dict(raw)


class MechanicsResult(BaseModel):
    resolved: list[ResolvedCheck] = Field(default_factory=list)  # in plan order
    # actor_id → that actor's sheet after this beat's checks, for every actor a check changed
    sheets: dict[str, dict[str, Any]] = Field(default_factory=dict)
    # actor_id → a first sheet the engine built for an NPC so its check could roll (D-114)
    built: dict[str, dict[str, Any]] = Field(default_factory=dict)
    # in-fiction days the acting character's checks took (D-155): a night slept
    days: int = 0
    # those among `sheets` another's check changed: someone helped (D-154)
    helped: set[str] = Field(default_factory=set)
    # actor_id → the sheet the store had when the engine read it for these checks (D-139)
    read: dict[str, dict[str, Any] | None] = Field(default_factory=dict)

    @property
    def checks(self) -> list[CheckResult]:
        return [r.result for r in self.resolved]


def encounter_trigger(ruleset: Ruleset, plan: BeatPlan) -> PlanMechanic | None:
    """The first plan mechanic that invokes an encounter-starting affordance, or None. The
    encounter loop calls this and acts on it (docs/06, D-29)."""
    starters = {a.id for a in ruleset.affordances() if a.starts_encounter}
    return next((m for m in plan.mechanics if m.affordance in starters), None)


def resolve_mechanics(
    ruleset: Ruleset,
    plan: BeatPlan,
    sheets: dict[str, dict[str, Any]],
    pc_actor_id: str,
    rng: Rng,
    holdings: dict[str, list[Holding]] | None = None,
    modifiers: dict[str, Any] | None = None,
    reach: dict[int, list[str]] | None = None,
    aims: dict[int, str] | None = None,
    passive: set[str] | None = None,
) -> MechanicsResult:
    """Resolve the plan's NON-encounter affordance checks. `sheets` maps actor_id → opaque sheet
    dict (not modified); a mechanic on an unsheeted actor is skipped (nothing to roll). A check
    that changed its actor's sheet is threaded into that actor's NEXT check — a second push sees
    the first one's strain. Deterministic: every draw is from `rng`, so the same seed + plan
    reproduces the same results. `holdings` is what each actor holds (D-112), handed to the
    ruleset on its check; a ruleset may ignore it. `modifiers` is what the game says bears on the
    ACTING character's checks this beat (D-130): handed to the ruleset on those checks only, never
    on another actor's, and read by the engine not at all. `reach` is, by a mechanic's place in the
    plan, whom an acting character's check may reach (D-154): the ruleset is given their sheets
    and may hand back ones it changed, never anyone else's. `aims` is who each is for, reachable or
    not (D-160). `passive` are those who
    can be helped and not made to act: another player's character."""
    aff_by_id = {a.id: a for a in ruleset.affordances()}
    current = dict(sheets)
    out = MechanicsResult()
    for i, m in enumerate(plan.mechanics):
        aff = aff_by_id.get(m.affordance)
        if aff is None or aff.starts_encounter:
            continue  # unknown (validation should have caught) or encounter-starting (the loop)
        actor_id = m.actor or pc_actor_id
        sheet = current.get(actor_id)
        if sheet is None or actor_id in (passive or ()):
            continue  # unsheeted actor — no check to make
        mods = dict(modifiers or {}) if actor_id == pc_actor_id else {}
        near = (reach or {}).get(i, []) if actor_id == pc_actor_id else []
        others = {a: current[a] for a in near if a in current and a != actor_id}
        req = CheckRequest(
            sheet=sheet,
            stat=aff.stat,
            difficulty=aff.difficulty,
            modifiers=mods,
            holdings=(holdings or {}).get(actor_id, []),
            context=m.context,
            actor=actor_id,
            target=(aims or {}).get(i, near[0] if near else "") if actor_id == pc_actor_id else "",
            others=others,
        )
        result = ruleset.resolve_check(req, rng)
        out.resolved.append(
            ResolvedCheck(
                actor_id=actor_id,
                affordance=aff.id,
                result=result,
                modifiers=mods,
                context=m.context,
            )
        )
        if result.sheet is not None and result.sheet != sheet:
            current[actor_id] = out.sheets[actor_id] = result.sheet
        if actor_id == pc_actor_id:
            out.days = max(out.days, result.days)
        for other, after in result.others.items():
            if other in others and after != others[other]:
                current[other] = out.sheets[other] = after
                out.helped.add(other)
    return out
