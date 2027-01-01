"""CheckResolved (D-64): every resolved free-roam check commits its outcome — in the ruleset's own
band — so a world's reaction rules can answer it. Seventh Vault (G-2) wanted exactly this: "every
failed check +1 heat; heat >= 3 → lockdown", which no event could express before.
"""

from collections.abc import AsyncIterator
from typing import ClassVar

from uro_core.adapters.postgres.store import PostgresEventStore
from uro_core.domain.ids import new_id
from uro_core.pipeline.engine import Engine
from uro_core.pipeline.mechanics import ResolvedCheck
from uro_core.pipeline.plan import BeatPlan, PlanMechanic
from uro_core.providers.adapters.stub import hashing_embedding
from uro_core.providers.base import CompletionRequest
from uro_core.providers.router import ProviderRouter
from uro_core.rulesets import registry
from uro_core.rulesets.base import CharSpec, CheckResult
from uro_core.rulesets.rng import Rng
from uro_core.rulesets.uro_basic import UroBasic


class _Stub:
    async def stream(self, req: CompletionRequest) -> AsyncIterator[str]:
        yield "The vault hums."

    async def complete(self, req: CompletionRequest) -> str:
        return '{"actors": [], "claims": []}'

    async def embed(self, texts: list[str]) -> list[list[float]]:
        return [hashing_embedding(t) for t in texts]


class _AlwaysFails(UroBasic):
    def resolve_check(self, req, rng):  # type: ignore[no-untyped-def]
        return CheckResult(outcome="failure", trace="d20 (1) → failure")


async def _campaign(store: PostgresEventStore, ruleset_id: str, rule_pack: dict | None = None):  # type: ignore[no-untyped-def,type-arg]
    world = await store.create_world(
        f"Vault-{new_id()}", ruleset_id=ruleset_id, rule_pack=rule_pack
    )
    sheet = registry.resolve(ruleset_id).new_character(CharSpec(), Rng(0))
    return await store.start_campaign(
        world.world_id,
        world.main_branch_id,
        participant_id="p1",
        new_pc_name="Ash",
        new_pc_id=f"a:ash-{new_id()}",
        pc_sheet=sheet,
        ruleset_id=ruleset_id,
    )


async def test_each_check_commits_its_outcome(store: PostgresEventStore) -> None:
    campaign = await _campaign(store, "uro-pool")
    pc = await store.campaign_pc(campaign.campaign_id)
    engine = Engine(
        store, ProviderRouter(bindings={}, default=_Stub()), ruleset=registry.resolve("uro-pool")
    )
    plan = BeatPlan(
        mechanics=[PlanMechanic(affordance="talk_down"), PlanMechanic(affordance="investigate")]
    )
    preview = await engine.preview_beat(campaign, "p1", "I talk, then look", plan=plan)
    assert [e.event_type for e in preview].count("CheckResolved") == 2

    result = await engine.run_beat(campaign, "p1", "I talk, then look", plan=plan)
    async with store.pool.acquire() as conn:
        rows = await conn.fetch(
            "SELECT payload, caused_by FROM events WHERE commit_id = $1 "
            "AND event_type = 'CheckResolved' ORDER BY seq",
            result.commit_id,
        )
    assert [r["payload"]["affordance"] for r in rows] == ["talk_down", "investigate"]
    assert all(r["payload"]["actor_id"] == pc for r in rows)
    assert {r["payload"]["outcome"] for r in rows} <= {"fail", "success", "triumph"}  # Pool's band
    assert all(r["caused_by"]["kind"] == "ruleset" for r in rows)
    assert [r["payload"]["trace"] for r in rows] == result.check_traces


async def test_a_heat_meter_rises_on_every_failed_check(store: PostgresEventStore) -> None:
    # `per_event: true` makes the rule fire for EACH failed check — without it a rule fires once per
    # beat, so two failures in one beat would raise the heat by one (review).
    heat_up = {
        "id": "failure-raises-heat",
        "trigger": {"event": "CheckResolved", "where": {"outcome": "failure"}, "per_event": True},
        "then": [{"do": "adjust_counter", "scope_ref": "f:vault", "key": "heat", "delta": 1}],
        "scope": {"world": True},
    }
    once = {**heat_up, "id": "once-per-beat", "trigger": {**heat_up["trigger"], "per_event": False}}
    once["then"] = [{"do": "adjust_counter", "scope_ref": "f:vault", "key": "beats", "delta": 1}]
    campaign = await _campaign(
        store, "uro-basic", {"rules_api_version": 7, "rules": [heat_up, once], "agendas": []}
    )
    engine = Engine(store, ProviderRouter(bindings={}, default=_Stub()), ruleset=_AlwaysFails())
    plan = BeatPlan(mechanics=[PlanMechanic(affordance="sneak")] * 2)  # two failed checks a beat
    for _ in range(3):
        await engine.run_beat(campaign, "p1", "I slip past the guards", plan=plan)
    assert await store.get_counter(campaign.branch_id, "f:vault", "heat") == 6  # every failure
    assert await store.get_counter(campaign.branch_id, "f:vault", "beats") == 3  # once per beat

    class _AlwaysSucceeds(UroBasic):
        def resolve_check(self, req, rng):  # type: ignore[no-untyped-def]
            return CheckResult(outcome="success", trace="d20 (20) → success")

    lucky = Engine(store, ProviderRouter(bindings={}, default=_Stub()), ruleset=_AlwaysSucceeds())
    await lucky.run_beat(campaign, "p1", "I slip past the guards", plan=plan)
    assert await store.get_counter(campaign.branch_id, "f:vault", "heat") == 6  # a success: no heat


async def test_ashfall_talks_about_a_failed_check(store: PostgresEventStore) -> None:
    # The example pack's rule for the live pass: a failed check commits
    # a rumor about the Brinehouse, and a later scene there recalls it for the narrator.
    from pathlib import Path

    from uro_core.pipeline.recall import assemble_recall
    from uro_core.worldpack.create import import_pack
    from uro_core.worldpack.parse import parse_pack

    pack = parse_pack(Path(__file__).resolve().parents[3] / "worlds" / "ashfall")
    pack.manifest.name = f"Ashfall-{new_id()}"
    world = (await import_pack(store, pack)).world
    sheet = registry.resolve("uro-basic").new_character(CharSpec(), Rng(0))
    campaign = await store.start_campaign(
        world.world_id,
        world.main_branch_id,
        participant_id="p1",
        new_pc_name="Ash",
        new_pc_id=f"a:ash-{new_id()}",
        pc_sheet=sheet,
        ruleset_id="uro-basic",
    )
    engine = Engine(store, ProviderRouter(bindings={}, default=_Stub()), ruleset=_AlwaysFails())
    plan = BeatPlan(mechanics=[PlanMechanic(affordance="sneak")])
    await engine.run_beat(campaign, "p1", "I slip into the warehouse", plan=plan)

    rumors = await store.claims_about(campaign.branch_id, "p:brinehouse")
    assert [(c.origin, c.truth) for c in rumors] == [("module", "unknown")]  # testimony, not canon
    recall = await assemble_recall(
        store, campaign.branch_id, "I go back to the Brinehouse and listen", 8
    )
    assert rumors[0].claim_id in {c.claim_id for c in recall.claims}  # the narrator is shown it


# --- D-130: a game hands the acting character's checks its own modifiers ---


class _Reads(UroBasic):
    """Reports what each check was handed, so a test can see it arrive."""

    seen: ClassVar[list[dict]] = []  # type: ignore[type-arg]

    def resolve_check(self, req, rng):  # type: ignore[no-untyped-def]
        type(self).seen.append(dict(req.modifiers))
        tired = req.modifiers.get("tired")
        return CheckResult(outcome="failure" if tired else "success", trace=f"tired={tired}")


async def test_a_games_modifiers_reach_the_acting_characters_checks_and_are_recorded(
    store: PostgresEventStore,
) -> None:
    campaign = await _campaign(store, "uro-basic")
    _Reads.seen = []
    engine = Engine(store, ProviderRouter(bindings={}, default=_Stub()), ruleset=_Reads())
    plan = BeatPlan(mechanics=[PlanMechanic(affordance="persuade")])
    plain = await engine.run_beat(campaign, "p1", "I ask nicely", plan=plan)
    worn = await engine.run_beat(
        campaign, "p1", "I ask nicely", plan=plan, modifiers={"tired": True, "hunger": 2}
    )
    assert _Reads.seen == [{}, {"tired": True, "hunger": 2}]
    assert (plain.check_traces, worn.check_traces) == (["tired=None"], ["tired=True"])
    async with store.pool.acquire() as conn:
        rows = await conn.fetch(
            "SELECT commit_id, payload FROM events WHERE commit_id = ANY($1::text[]) "
            "AND event_type = 'CheckResolved'",
            [plain.commit_id, worn.commit_id],
        )
    by = {r["commit_id"]: r["payload"] for r in rows}
    assert "modifiers" not in by[plain.commit_id]  # an unhanded check reads as it always did
    assert by[worn.commit_id]["modifiers"] == {"tired": True, "hunger": 2}


async def test_modifiers_are_fenced_and_never_reach_another_actors_check() -> None:
    import pytest
    from uro_core.pipeline.mechanics import check_modifiers, resolve_mechanics

    assert check_modifiers(None) == {} and check_modifiers({"a": 1, "b": "x", "c": False}) != {}
    for bad in (["tired"], {"deep": {"er": 1}}, {"": 1}, {"k" * 41: 1}, {"k": "v" * 81}):
        with pytest.raises(ValueError):
            check_modifiers(bad)
    with pytest.raises(ValueError):
        check_modifiers({f"k{i}": i for i in range(17)})

    _Reads.seen = []
    ruleset = _Reads()
    sheet = ruleset.new_character(CharSpec(), Rng(0))
    plan = BeatPlan(
        mechanics=[
            PlanMechanic(affordance="persuade"),
            PlanMechanic(affordance="persuade", actor="a:npc"),
        ]
    )
    resolve_mechanics(
        ruleset, plan, {"a:pc": sheet, "a:npc": sheet}, "a:pc", Rng(1), modifiers={"tired": True}
    )
    assert _Reads.seen == [{"tired": True}, {}]  # the acting character's, and nobody else's


# --- D-159: the narrator is told what a check was for ---


class _Hears(_Stub):
    """Keeps what the narrator was sent."""

    def __init__(self) -> None:
        self.sent: list[str] = []

    async def stream(self, req: CompletionRequest) -> AsyncIterator[str]:
        self.sent.append("\n".join(m.content for m in req.messages))
        yield "She signs."


async def test_the_narrator_is_told_what_was_tried(store: PostgresEventStore) -> None:
    campaign = await _campaign(store, "uro-basic")
    hears = _Hears()
    engine = Engine(
        store, ProviderRouter(bindings={}, default=hears), ruleset=registry.resolve("uro-basic")
    )
    plan = BeatPlan(
        mechanics=[
            PlanMechanic(affordance="persuade", context="win Maren over to\nsigning the paper"),
            PlanMechanic(affordance="sneak"),
        ]
    )
    result = await engine.run_beat(campaign, "p1", "I put the paper to her", plan=plan)
    first, second = result.check_traces
    assert f"- {first} (what was tried: win Maren over to signing the paper)\n" in hears.sent[0]
    assert f"- {second}\n" in hears.sent[0]
    # the record and the client keep the rules' own line
    assert "what was tried" not in first + second


def test_what_was_tried_is_short_and_said_once() -> None:
    def told(trace: str, context: str) -> str:
        return ResolvedCheck(
            actor_id="a:x",
            affordance="use-power",
            result=CheckResult(outcome="success", trace=trace),
            context=context,
        ).told

    assert told("casts Cure Wounds", "cure wounds") == "casts Cure Wounds"
    assert told("sneak 12: success", " \n ") == "sneak 12: success"
    assert len(told("sneak 12: success", "x" * 5000)) < 260
