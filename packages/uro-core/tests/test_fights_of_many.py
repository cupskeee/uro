"""A fight with more than two in it (D-152): the plan names several foes and who fights beside the
player's character, and the turn that opens a fight says its first move is still to be made."""

from collections.abc import AsyncIterator
from typing import Any

import pytest
from uro_core.adapters.postgres.store import PostgresEventStore
from uro_core.characters import join_campaign, start_campaign
from uro_core.domain.events import actor_created, actor_died, sheet_updated
from uro_core.domain.ids import new_id
from uro_core.pipeline.encounter import TurnChoice, fighters_of
from uro_core.pipeline.engine import BeatResult, Engine
from uro_core.pipeline.extraction import Extraction, ProposedActor, run_gauntlet
from uro_core.pipeline.plan import (
    BeatPlan,
    PlanFoe,
    PlanMechanic,
    parse_plan,
    read_ref,
    same_kind,
    validate_plan,
)
from uro_core.providers.adapters.stub import hashing_embedding
from uro_core.providers.base import CompletionRequest
from uro_core.providers.router import ProviderRouter
from uro_core.rulesets import registry
from uro_core.rulesets.base import (
    CharSpec,
    ThreatScale,
    read_threat,
    split_threat,
    threat_problem,
    threat_scale,
)
from uro_core.rulesets.rng import Rng


class _Narrator:
    """Keeps what it was asked to tell."""

    def __init__(self) -> None:
        self.asked = ""

    async def stream(self, req: CompletionRequest) -> AsyncIterator[str]:
        self.asked = "\n".join(m.content for m in req.messages)
        yield "Steel rings."

    async def complete(self, req: CompletionRequest) -> str:
        return '{"actors": [], "claims": []}'

    async def embed(self, texts: list[str]) -> list[list[float]]:
        return [hashing_embedding(t) for t in texts]


async def _begin(
    store: PostgresEventStore, ruleset: str = "uro-basic", encounters: str = "turns"
) -> tuple[Engine, Any, _Narrator]:
    world = await store.create_world(f"Many-{new_id()}", ruleset_id=ruleset)
    c = await start_campaign(
        store,
        world.world_id,
        world.main_branch_id,
        participant_id="p1",
        new_pc_name="Ada",
        spec={"class": "fighter", "level": 3} if ruleset == "uro-5e" else {},
        seed=11,
        encounters=encounters,
    )
    await store.append_beat(
        c.branch_id,
        [
            actor_created(actor_id="a:brute", name="Brute"),
            actor_created(actor_id="a:tobin", name="Tobin"),
            actor_created(actor_id="a:ghost", name="Old Wen"),
            actor_died(actor_id="a:ghost"),
        ],
    )
    narrator = _Narrator()
    rules = await registry.resolve_for_campaign(store, c)
    return Engine(store, ProviderRouter(bindings={}, default=narrator), ruleset=rules), c, narrator


def _attack(ruleset_engine: Engine, **who: Any) -> BeatPlan:
    rules = ruleset_engine._ruleset
    assert rules is not None
    first = next(a for a in rules.affordances() if a.starts_encounter)
    return BeatPlan(mechanics=[PlanMechanic(affordance=first.id, **who)])


async def _sides(store: PostgresEventStore, branch: str) -> dict[str, list[str]]:
    ((started, log),) = await store.open_encounters(branch)
    sides: dict[str, list[str]] = {}
    for c in fighters_of(started, log):
        actor = await store.get_actor(branch, c.actor_id)
        assert actor is not None
        sides.setdefault(c.team, []).append(actor.name)
    return sides


async def _to_the_end(engine: Engine, c: Any, beat: BeatResult) -> BeatResult:
    for _ in range(80):
        if beat.encounter is None:
            return beat
        spec = next(
            (a for a in beat.encounter.legal_actions if a.targets), beat.encounter.legal_actions[0]
        )
        target = spec.targets[0] if spec.targets else None
        beat = await engine.run_beat(
            c, "p1", spec.kind, action=TurnChoice(kind=spec.kind, target_id=target)
        )
    raise AssertionError("the fight never ended")


@pytest.mark.parametrize("ruleset", ["uro-basic", "uro-pbta", "uro-pool", "uro-5e"])
async def test_several_foes_and_a_friend_all_fight(store: PostgresEventStore, ruleset: str) -> None:
    engine, c, narrator = await _begin(store, ruleset)
    plan = _attack(
        engine,
        target="a:brute",
        foes=[PlanFoe(name="[a:brute]"), PlanFoe(name="a dock rat", count=2)],
        allies=["Tobin"],
    )
    beat = await engine.run_beat(c, "p1", "Tobin and I rush Brute and his rats", plan=plan)
    assert beat.encounter is not None
    sides = await _sides(store, c.branch_id)
    assert sides["aggressor"] == ["Ada", "Tobin"]
    if ruleset == "uro-5e":  # one sheet stands for both, and both are there
        assert sides["defender"] == ["Brute", "a dock rat"]
        assert beat.encounter.view is not None and len(beat.encounter.view["people"]) == 5
        # the second rat is a dock rat too, and no more named by its stat block than the first
        assert {p["name"] for p in beat.encounter.view["people"]} == {""}
        assert "a dock rat (2 of them)" in narrator.asked
    else:
        assert sides["defender"] == ["Brute", "a dock rat", "a dock rat 2"]
    assert "Ada, Tobin against Brute, a dock rat" in narrator.asked
    await _to_the_end(engine, c, beat)
    assert await store.open_encounters(c.branch_id) == []


async def test_a_fight_in_one_turn_takes_them_all_too(store: PostgresEventStore) -> None:
    engine, c, narrator = await _begin(store, encounters="auto")
    plan = _attack(engine, foes=[PlanFoe(name="guard", count=3)])
    beat = await engine.run_beat(c, "p1", "I fight the guards", plan=plan)
    assert [k.name for k in beat.created] == ["guard", "guard 2", "guard 3"]
    assert "NOT struck" not in narrator.asked


async def test_the_first_move_is_still_the_players(store: PostgresEventStore) -> None:
    engine, c, narrator = await _begin(store)
    beat = await engine.run_beat(c, "p1", "I cleave Brute", plan=_attack(engine, target="a:brute"))
    assert beat.encounter is not None
    assert "A fight breaks out: Ada against Brute." in narrator.asked
    assert "has NOT struck, cast or hit anything yet" in narrator.asked


async def test_the_narrator_hears_who_is_in_it_every_turn(store: PostgresEventStore) -> None:
    """D-161: live, a friend the player's words put in the fight, and who wasn't, felled a man."""
    engine, c, narrator = await _begin(store)
    await engine.run_beat(
        c, "p1", "With Tobin at my side I cleave Brute", plan=_attack(engine, target="a:brute")
    )
    assert "Ada against Brute. Nobody else fights." in narrator.asked
    narrator.asked = ""
    choice = TurnChoice(kind="attack", target_id="a:brute")
    await engine.run_beat(c, "p1", "Back to back with Tobin", action=choice)
    assert "In this fight: Ada against Brute. Nobody else fights." in narrator.asked


async def test_who_is_not_brought_in(store: PostgresEventStore) -> None:
    engine, c, _ = await _begin(store)
    pc = await store.campaign_pc(c.campaign_id)
    plan = _attack(
        engine,
        foe="the guard",
        # the same guard twice, an id nobody has, the player's own character and nobody
        foes=[
            PlanFoe(name="guard"),
            PlanFoe(name="a:nobody"),
            PlanFoe(name=pc),
            PlanFoe(name="none"),
        ],
        # the dead, the one attacking, an unknown name, and the same friend twice
        allies=["a:ghost", pc, "Nobody Here", "a:tobin", "Tobin"],
    )
    await engine.run_beat(c, "p1", "I attack", plan=plan)
    assert await _sides(store, c.branch_id) == {
        "aggressor": ["Ada", "Tobin"],
        "defender": ["guard"],
    }


async def test_a_crowd_has_an_end(store: PostgresEventStore) -> None:
    engine, c, _ = await _begin(store)
    foes = [PlanFoe(name="rat", count=12), PlanFoe(name="wolf", count=12)]
    await engine.run_beat(c, "p1", "All of them", plan=_attack(engine, foes=foes))
    assert len((await _sides(store, c.branch_id))["defender"]) == 6


def test_a_models_near_misses_are_read() -> None:
    plan = parse_plan(
        '{"mechanics": [{"affordance": "attack", "allies": "a:tobin", "foes": ['
        '"a thug", {"name": "rat", "count": "3", "threat": null}, {"name": ""}, 7,'
        '{"name": "wolf", "count": -2}, {"name": "bat", "count": 900}]},'
        '{"affordance": "attack", "foes": null, "allies": null}]}'
    )
    assert plan is not None
    first, second = plan.mechanics
    assert [(f.name, f.count) for f in first.foes] == [
        ("a thug", 1),
        ("rat", 3),
        ("wolf", 1),
        ("bat", 12),
    ]
    assert first.allies == ["a:tobin"] and second.foes == [] and second.allies == []


# --- what the review found (2027-01-01) ---


@pytest.mark.parametrize(
    ("said", "read"),
    [
        ("- Brute [a:brute] (thug)", "a:brute"),
        ("Brute [a:brute]", "a:brute"),
        ("[a:brute]", "a:brute"),
        ("[Brute]", "Brute"),
        ("Ada [01MB87ECCH5YJC7WAVMBCJ0BZQ]", "01MB87ECCH5YJC7WAVMBCJ0BZQ"),
        ("bruiser [wounded]", "bruiser"),
        (" a dock rat ", "a dock rat"),
        ("", ""),
    ],
)
def test_a_person_is_read_as_the_prompt_lists_them(said: str, read: str) -> None:
    assert read_ref(said) == read


def test_an_attack_on_nobody_known_is_asked_again() -> None:
    rules = registry.resolve("uro-basic").affordances()
    attack = next(a.id for a in rules if a.starts_encounter)

    def errors(**who: Any) -> list[str]:
        plan = BeatPlan(mechanics=[PlanMechanic(affordance=attack, **who)])
        return validate_plan(plan, rules, {"a:brute"})

    assert errors(foes=[PlanFoe(name="a:bruiser", count=2)])
    # one of several is passed over, as before
    assert not errors(foes=[PlanFoe(name="a:bruiser"), PlanFoe(name="rat")])
    assert not errors(target="a:brute", foes=[PlanFoe(name="a:bruiser")])
    one = parse_plan(
        '{"mechanics": [{"affordance": "attack", "foes": {"name": "rat", "count": 2}}]}'
    )
    assert one is not None and [(f.name, f.count) for f in one.mechanics[0].foes] == [("rat", 2)]


@pytest.mark.parametrize("ruleset", ["uro-basic", "uro-5e"])
async def test_nobody_is_there_twice_or_missing(store: PostgresEventStore, ruleset: str) -> None:
    grouped = ruleset == "uro-5e"

    async def foes(target: str, *listed: PlanFoe) -> list[str]:
        engine, c, _ = await _begin(store, ruleset)
        plan = _attack(engine, target=target, foes=list(listed), allies=["Tobin [a:tobin]"])
        await engine.run_beat(c, "p1", "I attack Brute", plan=plan)
        sides = await _sides(store, c.branch_id)
        assert sides["aggressor"] == ["Ada", "Tobin"]
        return sides["defender"]

    rat = PlanFoe(name="rat")
    # the one attacked, listed again as the prompt shows them or in words
    for again in ("Brute [a:brute]", "[Brute]", "the brute"):
        assert await foes("a:brute", PlanFoe(name=again), rat) == ["Brute", "rat"], again
    # three of a kind, one of whom the world knows
    three = await foes("", PlanFoe(name="brute", count=3))
    assert three == (["Brute", "brute 2"] if grouped else ["Brute", "brute 2", "brute 3"])
    # two entries of one kind
    assert await foes("", rat, rat) == (["rat"] if grouped else ["rat", "rat 2"])
    # the dead are not fought
    assert await foes("", PlanFoe(name="a:ghost"), rat) == ["rat"]


@pytest.mark.parametrize("ruleset", ["uro-basic", "uro-5e"])
async def test_the_one_attacked_is_counted_once(store: PostgresEventStore, ruleset: str) -> None:
    """Live, two bruisers came and three fought: the nearer was named in `foe`, by his club, and
    both were listed in `foes`."""

    async def foes(foe: str, *listed: PlanFoe) -> int:
        engine, c, _ = await _begin(store, ruleset)
        plan = _attack(engine, foe=foe, foes=list(listed))
        await engine.run_beat(c, "p1", "I attack the nearer one", plan=plan)
        ((started, log),) = await store.open_encounters(c.branch_id)
        return sum(
            max(1, int(f.sheet.get("count", 1)))
            for f in fighters_of(started, log)
            if f.team == "defender"
        )

    two = PlanFoe(name="wreck-crew bruiser", count=2)
    assert await foes("wreck-crew bruiser with a club", two) == 2
    assert await foes("the nearer wreck-crew bruiser", two) == 2
    # someone else is one more, and so is a single other of the kind
    assert await foes("crew captain", two) == 3
    assert await foes("bruiser with a club", PlanFoe(name="bruiser")) == 2


@pytest.mark.parametrize(
    ("one", "other", "same"),
    [
        ("bruiser with a club", "bruiser", True),
        ("bruiser", "wreck-crew bruiser", True),
        ("bruiser in a red cap", "bruiser with a club", True),
        ("guard captain", "guard", False),
        ("captain of the guard", "guard", False),
        ("with a club", "bruiser", False),
    ],
)
def test_words_for_one_kind(one: str, other: str, same: bool) -> None:
    assert same_kind(one, other) is same_kind(other, one) is same


async def test_the_foe_of_an_earlier_fight_is_not_doubled(store: PostgresEventStore) -> None:
    engine, c, _ = await _begin(store)
    made = actor_created(actor_id="a:old", name="bruiser", provenance="foe")
    await store.append_beat(c.branch_id, [made])
    plan = _attack(engine, target="a:old", foes=[PlanFoe(name="bruiser"), PlanFoe(name="rat")])
    await engine.run_beat(c, "p1", "I attack the bruiser", plan=plan)
    assert (await _sides(store, c.branch_id))["defender"] == ["bruiser", "rat"]


async def test_a_beaten_friend_does_not_fight(store: PostgresEventStore) -> None:
    engine, c, narrator = await _begin(store)
    rules = registry.resolve("uro-basic")
    sheet = {**rules.new_character(CharSpec(), Rng(0)), "hp": 0}
    down = sheet_updated(actor_id="a:tobin", sheet=sheet, ruleset_id="uro-basic")
    await store.append_beat(c.branch_id, [down])
    plan = _attack(engine, target="a:brute", allies=["a:tobin"])
    await engine.run_beat(c, "p1", "Tobin and I attack Brute", plan=plan)
    assert (await _sides(store, c.branch_id))["aggressor"] == ["Ada"]
    assert "Ada against Brute" in narrator.asked


async def test_another_players_character_listed_first_stops_nothing(
    store: PostgresEventStore,
) -> None:
    engine, c, _ = await _begin(store)
    await join_campaign(store, c, participant_id="p2", new_pc_name="Bo")
    plan = _attack(engine, foes=[PlanFoe(name="Bo"), PlanFoe(name="guard")])
    await engine.run_beat(c, "p1", "I attack", plan=plan)
    assert await _sides(store, c.branch_id) == {"aggressor": ["Ada"], "defender": ["guard"]}


async def test_what_was_done_before_the_blow_is_told(store: PostgresEventStore) -> None:
    engine, c, narrator = await _begin(store, "uro-5e")
    plan = BeatPlan(
        mechanics=[
            PlanMechanic(affordance="stealth", context="creep up on him"),
            *_attack(engine, target="a:brute").mechanics,
        ]
    )
    beat = await engine.run_beat(c, "p1", "I creep up on Brute and strike", plan=plan)
    assert f"- {beat.check_traces[0]} (what was tried: creep up on him)" in narrator.asked
    assert "HAS happened" in narrator.asked and "NOT struck or hit anyone yet" in narrator.asked
    assert "NOT struck, cast or hit anything" not in narrator.asked


async def test_a_foe_is_made_knowing_who_it_faces(store: PostgresEventStore) -> None:
    """D-163: the ruleset is told the other side's sheets and how many stand on the foe's own, and
    the narrator how the game has them look."""
    engine, c, narrator = await _begin(store)
    rules = engine._ruleset
    assert rules is not None
    seen: list[CharSpec] = []
    plain = rules.new_character

    def watched(spec: CharSpec, rng: Rng) -> dict[str, Any]:
        seen.append(spec)
        return plain(spec, rng)

    rules.new_character = watched  # type: ignore[method-assign]
    rules.looks = lambda sheet: "red  and huge"  # type: ignore[attr-defined]
    plan = _attack(
        engine,
        target="a:brute",
        foes=[PlanFoe(name="a:brute"), PlanFoe(name="ogre", threat="Deadly", count=2)],
    )
    await engine.run_beat(c, "p1", "I rush Brute and his ogres", plan=plan)
    pc = await store.campaign_pc(c.campaign_id)
    mine = await store.get_sheet(c.branch_id, pc)
    # the first is Brute's as those against him would meet it; then his own, and the two made here
    assert all(s.facing == [mine] and s.side == 3 for s in seen[1:])
    assert [s.threat for s in seen] == ["", "", "deadly", "deadly"]
    assert "ogre [as the game has them: red and huge]" in narrator.asked


async def test_the_narrator_knows_how_someone_looks_before_any_fight(
    store: PostgresEventStore,
) -> None:
    """D-166: read from a sheet they would get, which isn't kept; nothing of whom nothing is noted,
    and a ruleset that fails at it never fails the turn."""
    engine, c, narrator = await _begin(store)
    rules = engine._ruleset
    assert rules is not None
    await store.append_beat(
        c.branch_id, [actor_created(actor_id="a:grusk", name="Grusk", threat="deadly")]
    )
    rules.looks = lambda sheet: "purple"  # type: ignore[attr-defined]
    await engine.run_beat(c, "p1", "I ask Tobin about Grusk", plan=BeatPlan())
    assert "Grusk [as the game has them: purple]" in narrator.asked
    assert "Tobin [" not in narrator.asked and "Ada [" not in narrator.asked
    assert await store.get_sheet(c.branch_id, "a:grusk") is None

    def broken(spec: CharSpec, rng: Rng) -> dict[str, Any]:
        raise RuntimeError("no such foe")

    rules.new_character = broken  # type: ignore[method-assign]
    await engine.run_beat(c, "p1", "I ask again about Grusk", plan=BeatPlan())
    assert "Grusk" in narrator.asked and "[as the game" not in narrator.asked


@pytest.mark.parametrize(
    ("said", "read"),
    [
        ("Deadly", "deadly"),
        ("ogre", "ogre"),
        ("dire wolf", "dire-wolf"),
        ("deadly  Ogre", "deadly ogre"),
        ("weak dire wolf", "weak dire-wolf"),
        ("deadly dragonling", "deadly"),
        ("ogre chieftain", ""),
        ("", ""),
    ],
)
def test_a_threat_is_a_word_a_kind_or_both(said: str, read: str) -> None:
    scale = ThreatScale(words=("weak", "deadly"), measures="x", kinds=("ogre", "dire-wolf"))
    assert read_threat(said, scale.words, scale.kinds) == read
    assert " ".join(x for x in split_threat(scale, read) if x) == read


async def test_a_word_and_a_kind_are_kept_on_someone_met(store: PostgresEventStore) -> None:
    _, c, _ = await _begin(store)
    events = await run_gauntlet(
        store,
        c.branch_id,
        Extraction(actors=[ProposedActor(name="Grub", threat="deadly ogre")]),
        threat_words=("weak", "deadly"),
        threat_kinds=("ogre",),
    )
    assert [e.payload["threat"] for e in events if e.event_type == "ActorCreated"] == [
        "deadly ogre"
    ]


async def test_a_word_joins_a_kind_noted_before_it(store: PostgresEventStore) -> None:
    """Live: "the ogre Grusk" in one turn, and how deadly only in a later one."""
    _, c, _ = await _begin(store)

    async def told(name: str, threat: str) -> str:
        events = await run_gauntlet(
            store,
            c.branch_id,
            Extraction(actors=[ProposedActor(name=name, threat=threat)]),
            threat_words=("weak", "deadly"),
            threat_kinds=("ogre", "troll"),
        )
        if events:
            await store.append_beat(c.branch_id, events)
        rows = (await store.query_across([c.branch_id], ["actors"]))[c.branch_id]["actors"]
        return str(next(r["threat"] for r in rows if r["name"] == name))

    assert await told("Grusk", "ogre") == "ogre"
    assert await told("Grusk", "deadly") == "deadly ogre"
    assert await told("Grusk", "weak troll") == "deadly ogre"  # what was first noted stands
    assert await told("Brute", "deadly") == "deadly"  # known, and nothing noted yet
    assert await told("Brute", "deadly troll") == "deadly troll"
    assert await told("Brute", "weak") == "deadly troll"


def _watch(engine: Engine) -> list[CharSpec]:
    """Every spec the engine has a sheet built from, under a scale that has an ogre in it."""
    rules = engine._ruleset
    assert rules is not None
    seen: list[CharSpec] = []
    plain = rules.new_character

    def watched(spec: CharSpec, rng: Rng) -> dict[str, Any]:
        seen.append(spec)
        return plain(spec.model_copy(update={"threat": ""}), rng)

    scale = ThreatScale(words=("weak", "deadly"), measures="x", kinds=("ogre",))
    rules.new_character = watched  # type: ignore[method-assign]
    rules.threat_scale = lambda: scale  # type: ignore[method-assign]
    return seen


async def _noted(store: PostgresEventStore, branch: str, actor_id: str) -> str:
    return (await store.actor_spec(branch, actor_id))[1]


@pytest.mark.parametrize(
    "who",
    [
        {"target": "a:grusk", "foe_threat": "deadly"},
        {"target": "Grusk", "foe_threat": "Deadly ogre"},
        {"foe": "Grusk", "foe_threat": "deadly"},
        {"target": "a:grusk", "foes": [PlanFoe(name="a:grusk", threat="deadly")]},
        {"target": "a:grusk", "foes": [PlanFoe(name="Grusk", threat="deadly")]},
        {"foes": [PlanFoe(name="a:grusk", threat="deadly"), PlanFoe(name="a:brute")]},
    ],
)
async def test_how_dangerous_someone_known_is_said_by_the_plan(
    store: PostgresEventStore, who: dict[str, Any]
) -> None:
    """Live: "the one that killed six Wardens" was said of a named ogre by the player alone."""
    engine, c, _ = await _begin(store)
    await store.append_beat(
        c.branch_id, [actor_created(actor_id="a:grusk", name="Grusk", threat="ogre")]
    )
    seen = _watch(engine)
    await engine.run_beat(c, "p1", "I attack Grusk, never beaten", plan=_attack(engine, **who))
    assert {s.threat for s in seen} - {""} == {"deadly ogre"}
    assert await _noted(store, c.branch_id, "a:grusk") == "deadly ogre"
    assert await _noted(store, c.branch_id, "a:brute") == ""


@pytest.mark.parametrize(
    ("was", "said", "stands"),
    [
        ("weak ogre", "deadly", "weak ogre"),  # what was first noted stands
        ("ogre", "", "ogre"),
        ("ogre", "colossal", "ogre"),  # no word of this game's
        ("", "deadly", "deadly"),
        ("minor", "deadly", "minor"),  # another game's word
    ],
)
async def test_what_was_noted_before_the_attack_stands(
    store: PostgresEventStore, was: str, said: str, stands: str
) -> None:
    engine, c, _ = await _begin(store)
    await store.append_beat(
        c.branch_id, [actor_created(actor_id="a:grusk", name="Grusk", threat=was)]
    )
    seen = _watch(engine)
    plan = _attack(engine, target="a:grusk", foe_threat=said)
    await engine.run_beat(c, "p1", "I attack Grusk", plan=plan)
    handed = "" if was == "minor" else stands  # a ruleset is never handed another game's word
    assert [s.threat for s in seen] == [handed]
    assert await _noted(store, c.branch_id, "a:grusk") == stands


async def test_a_sheet_once_made_is_not_sized_again_by_a_plan(store: PostgresEventStore) -> None:
    engine, c, _ = await _begin(store)
    sheet = registry.resolve("uro-basic").new_character(CharSpec(), Rng(0))
    await store.append_beat(
        c.branch_id, [sheet_updated(actor_id="a:brute", sheet=sheet, ruleset_id="uro-basic")]
    )
    seen = _watch(engine)
    plan = _attack(engine, target="a:brute", foe_threat="deadly")
    await engine.run_beat(c, "p1", "I attack Brute", plan=plan)
    assert seen == [] and await _noted(store, c.branch_id, "a:brute") == ""


async def test_a_companion_with_no_sheet_yet_is_faced_too(store: PostgresEventStore) -> None:
    engine, c, _ = await _begin(store)
    mara = actor_created(actor_id="a:mara", name="Mara", spec={"level": 5})
    grusk = actor_created(actor_id="a:grusk", name="Grusk", threat="deadly")
    await store.append_beat(c.branch_id, [mara, grusk])
    seen = _watch(engine)
    plan = _attack(engine, target="a:grusk", allies=["a:mara"])
    await engine.run_beat(c, "p1", "Mara and I attack Grusk", plan=plan)
    (foe,) = [s for s in seen if s.threat]
    mine = await store.get_sheet(c.branch_id, await store.campaign_pc(c.campaign_id))
    assert foe.facing == [mine, await store.get_sheet(c.branch_id, "a:mara")]


async def test_the_beaten_count_for_neither_side(store: PostgresEventStore) -> None:
    engine, c, _ = await _begin(store)
    sheet = {**registry.resolve("uro-basic").new_character(CharSpec(), Rng(0)), "hp": 0}
    await store.append_beat(
        c.branch_id,
        [
            actor_created(actor_id="a:grusk", name="Grusk", threat="deadly"),
            *(
                sheet_updated(actor_id=a, sheet=sheet, ruleset_id="uro-basic")
                for a in ("a:tobin", "a:brute")
            ),
        ],
    )
    seen = _watch(engine)
    plan = _attack(
        engine,
        target="a:grusk",
        allies=["a:tobin"],
        foes=[PlanFoe(name=n) for n in ("a:grusk", "a:brute")],
    )
    await engine.run_beat(c, "p1", "Tobin and I attack Grusk and Brute", plan=plan)
    (foe,) = seen
    assert foe.side == 1
    assert foe.facing == [
        await store.get_sheet(c.branch_id, await store.campaign_pc(c.campaign_id))
    ]
    assert await _sides(store, c.branch_id) == {"aggressor": ["Ada"], "defender": ["Grusk"]}


@pytest.mark.parametrize(
    ("foes", "noted"),
    [
        ([], ""),
        (
            [PlanFoe(name="a:brute", threat="weak"), PlanFoe(name="cultist", threat="deadly")],
            "weak",
        ),
    ],
)
async def test_a_word_for_someone_else_is_not_the_targets(
    store: PostgresEventStore, foes: list[PlanFoe], noted: str
) -> None:
    engine, c, _ = await _begin(store)
    _watch(engine)
    plan = _attack(
        engine, target="a:brute", foe="the hooded cultist", foe_threat="deadly", foes=foes
    )
    await engine.run_beat(c, "p1", "I attack Brute", plan=plan)
    assert await _noted(store, c.branch_id, "a:brute") == noted


async def test_a_check_before_the_fight_does_not_size_it(store: PostgresEventStore) -> None:
    """A check is rolled on a sheet made for one against the player's character; the fight after it
    knows who else is there."""
    engine, c, _ = await _begin(store)
    await store.append_beat(
        c.branch_id, [actor_created(actor_id="a:grusk", name="Grusk", threat="deadly")]
    )
    seen = _watch(engine)
    rules = engine._ruleset
    assert rules is not None
    check = next(a for a in rules.affordances() if not a.starts_encounter)
    attack = _attack(engine, target="a:grusk", foes=[PlanFoe(name="rat", count=3)])
    plan = BeatPlan(
        mechanics=[PlanMechanic(affordance=check.id, actor="a:grusk"), *attack.mechanics]
    )
    await engine.run_beat(c, "p1", "Grusk sniffs; I attack them all", plan=plan)
    assert [s.side for s in seen if s.threat] == [1, 4]  # the check's, then the fight's


def test_kinds_come_beside_words_never_alone() -> None:
    class Kinds:
        id = "kinds"

        def threat_scale(self) -> ThreatScale:
            return ThreatScale(words=(), measures="x", kinds=("ogre",))

    assert threat_scale(Kinds()) is None
    assert "reads no threat word" in (threat_problem(Kinds(), "ogre") or "")
