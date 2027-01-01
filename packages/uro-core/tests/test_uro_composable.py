"""D-114: `uro-composable`, the built-in ruleset whose whole game is its settings.

The two example definitions (`examples/definitions/`) share no vocabulary and play through the
same code; any of them plays under any resolver. Covers: settings validation, the resolvers' exact
odds, creation choices with guidance, checks and their effects, tags and modifiers, gear, growing
through a pending choice, fights (in order, simultaneous, leaving, joining), and a campaign played
on a definition through the engine. Deterministic (no LLM)."""

import json
import tomllib
from collections.abc import AsyncIterator
from copy import deepcopy
from pathlib import Path
from typing import Any

import pytest
from uro_core.adapters.postgres.store import PostgresEventStore
from uro_core.characters import (
    answer_character_choice,
    own_character,
    preview_character,
    rebuild_character,
    start_campaign,
)
from uro_core.domain.events import actor_created
from uro_core.domain.ids import new_id
from uro_core.pipeline.encounter import TurnChoice, run_encounter
from uro_core.pipeline.engine import Engine
from uro_core.pipeline.plan import BeatPlan, PlanMechanic
from uro_core.providers.adapters.stub import hashing_embedding
from uro_core.providers.base import CompletionRequest
from uro_core.providers.router import ProviderRouter
from uro_core.rulesets import registry
from uro_core.rulesets.base import (
    Action,
    ActionSpec,
    CharSpec,
    CharSpecError,
    CheckRequest,
    Combatant,
    Effect,
    EncounterCtx,
    Holding,
    answer_choice,
    build_character,
    creation_guidance,
    cues_of,
    fight_view,
    join_encounter,
    looks_of,
    pending_choices,
    spec_schema_of,
    standing,
    starting_holdings,
    turn_acts,
)
from uro_core.rulesets.rng import Rng
from uro_core.rulesets.uro_composable.resolvers import D20, Pool, TwoD6, odds

_DEFS = Path(__file__).resolve().parents[3] / "examples" / "definitions"
CLASSIC = tomllib.loads((_DEFS / "classic-six.toml").read_text())
FEELINGS = tomllib.loads((_DEFS / "six-feelings.toml").read_text())
_HERO = {
    "ratings": {"str": 3, "con": 3, "dex": 2, "wis": 2, "cha": 1, "int": 0},
    "picks": {"kits": ["soldier"]},
}


def _left(game: Any, spec: dict[str, Any]) -> dict[str, Any]:
    """What a build still wants, as the ruleset counts it (without the per-rating readings)."""
    guidance = creation_guidance(game, CharSpec(data=spec))
    assert guidance is not None
    return {"left": guidance["left"], "complete": guidance["complete"]}


def _game(config: dict[str, Any] | None = None) -> Any:
    return registry.resolve("uro-composable", "", config)


def _with(config: dict[str, Any], **definition: Any) -> dict[str, Any]:
    out = deepcopy(config)
    out["definition"].update(definition)
    return out


def _sheet(game: Any, spec: dict[str, Any] | None = None, threat: str = "") -> dict[str, Any]:
    return build_character(game, CharSpec(data=spec or {}, threat=threat), Rng(0))


def _check(game: Any, sheet: dict[str, Any], action: str, seed: int, **kw: Any) -> Any:
    return game.resolve_check(CheckRequest(sheet=sheet, stat=action, **kw), Rng(seed))


def _seed_for(game: Any, sheet: dict[str, Any], action: str, band: str, **kw: Any) -> int:
    for seed in range(500):
        if _check(game, sheet, action, seed, **kw).outcome == band:
            return seed
    raise AssertionError(f"{action} never came up {band}")


# --- settings ---


def test_with_no_settings_it_is_a_game_with_no_checks() -> None:
    game = _game()
    assert game.affordances() == []
    assert _sheet(game) == {
        "ratings": {},
        "tracks": {},
        "tags": [],
        "picks": {},
        "pending": [],
        "sizes": {},
        "pack": [],
        "lent": [],
        "looks": "",
    }
    assert game.downtime(_sheet(game), 30) is None
    assert pending_choices(game, _sheet(game)) == []


def test_it_is_listed_beside_the_other_built_ins() -> None:
    assert "uro-composable" in registry.available()
    assert registry.resolve("uro-basic").id == "uro-basic"  # the others are as they were


@pytest.mark.parametrize(
    ("change", "says"),
    [
        ({"colour": "red"}, "colour"),  # an unknown key anywhere
        ({"actions": [{"key": "x", "uses": ["nope"]}]}, "no rating 'nope'"),
        ({"actions": [{"key": "hold", "uses": ["str"]}]}, "a fight's own move"),
        ({"tracks": [{"key": "t", "at_min": "ghost"}]}, "no tag 'ghost'"),
        ({"encounter": {"by": "dex"}, "tracks": []}, "harm"),
        ({"advancement": None}, "role advance needs advancement"),
        ({"creation": [{"choice": "pick", "from": "nowhere"}]}, "no list 'nowhere'"),
        ({"creation": [{"choice": "array", "steps": [9]}]}, "on the scale"),
        ({"foes": [{"key": "a", "steps": 1, "threat": ["Not A Word"]}]}, "threat"),
        ({"foes": [{"key": "a", "steps": 1}]}, "name the threat words"),
        (
            {
                "advancement": {
                    "choice": "budget",
                    "points": 1,
                    "then": {"adjust": "xp", "by": "1d4"},
                }
            },
            "not dice",
        ),
        (
            {"ready_made": [{"name": "Nobody", "spec": {"ratings": {"str": 3}}}]},
            "doesn't build",
        ),
    ],
)
def test_settings_that_dont_hold_together_are_refused(change: dict[str, Any], says: str) -> None:
    with pytest.raises(ValueError, match=says):
        _game(_with(CLASSIC, **change))


def test_a_pools_push_names_a_track_the_game_has() -> None:
    config = {**FEELINGS, "resolver": {"kind": "pool", "push": {"track": "strain"}}}
    with pytest.raises(ValueError, match="no track 'strain'"):
        _game(config)
    assert _game({**FEELINGS, "resolver": {"kind": "pool", "push": {"track": "composure"}}})


# --- the resolvers ---


def _not_fail(resolver: Any, step: int, difficulty: str = "normal") -> float:
    return float(1 - odds(resolver, step, difficulty).get("fail", 0))  # type: ignore[arg-type]


def test_the_three_resolvers_are_close_at_normal_and_all_get_harder() -> None:
    d20, two, pool = D20(), TwoD6(), Pool()
    assert [round(_not_fail(d20, s), 2) for s in range(6)] == [0.45, 0.55, 0.65, 0.75, 0.85, 0.95]
    assert [round(_not_fail(two, s), 2) for s in range(6)] == [0.42, 0.58, 0.72, 0.83, 0.92, 0.92]
    assert [round(_not_fail(pool, s), 2) for s in range(6)] == [0.5, 0.5, 0.75, 0.88, 0.94, 0.97]
    for step in range(1, 5):  # an ordinary rating: within 15 points of each other
        chances = [_not_fail(r, step) for r in (d20, two, pool)]
        assert max(chances) - min(chances) <= 0.15
    for resolver in (d20, two, pool):
        for step in range(6):
            by_difficulty = [
                _not_fail(resolver, step, d) for d in ("easy", "normal", "hard", "extreme")
            ]
            assert by_difficulty == sorted(by_difficulty, reverse=True)
            assert sum(odds(resolver, step, "normal").values()) == 1
        ladder = [_not_fail(resolver, s) for s in range(6)]
        assert ladder == sorted(ladder)  # a better rating never does worse
    assert "cost" in odds(two, 2, "normal") and "cost" not in odds(d20, 2, "normal")
    assert "great" not in odds(two, 5, "easy") and "great" in odds(TwoD6(great=True), 5, "easy")


@pytest.mark.parametrize("kind", ["d20", "2d6", "pool"])
def test_one_vocabulary_plays_under_any_resolver(kind: str) -> None:
    game = _game({**FEELINGS, "resolver": {"kind": kind}})
    sheet = _sheet(
        game,
        {"ratings": {"anger": 3, "fear": 2, "joy": 2, "sadness": 1, "disgust": 1, "surprise": 0}},
    )
    seen = {_check(game, sheet, "lash_out", seed).outcome for seed in range(200)}
    assert seen <= set(game.resolver.bands) and len(seen) >= 2
    view = _check(game, sheet, "lash_out", 1).player_view
    assert view["action"] == "lash_out" and view["rating"] == "anger" and view["word"] == "strong"
    assert view["dice"] and view["band"] in game.resolver.bands


# --- creation ---


def test_an_array_and_a_pick_make_a_character_and_guidance_counts_what_is_left() -> None:
    game = _game(CLASSIC)
    sheet = _sheet(game, _HERO)
    assert sheet["ratings"] == _HERO["ratings"] and sheet["picks"] == {"kits": ["soldier"]}
    assert sheet["tracks"]["hp"] == {"value": 12, "min": 0, "max": 12}  # 6 + 2 x con 3
    held = starting_holdings(game, CharSpec(data=_HERO))
    assert [(h.name, h.data) for h in held] == [
        ("sword", {}),
        ("mail shirt", {"tags": ["armor"]}),
        ("shield", {"tags": ["shield"]}),
    ]
    assert _left(game, _HERO) == {"left": [], "complete": True}

    half = {"ratings": {"str": 3, "con": 3}}
    with pytest.raises(CharSpecError) as err:
        _sheet(game, half)
    assert {tuple(p.loc) for p in err.value.problems} == {("ratings",), ("picks", "kits")}
    assert _left(game, half) == {
        "left": [
            {"choice": "array", "steps": [0, 1, 2, 2]},
            {"choice": "pick", "key": "kits", "count": 1},
        ],
        "complete": False,
    }
    # an empty spec is still the default character (what an unsheeted actor gets) ...
    assert _sheet(game)["ratings"] == dict.fromkeys(["str", "dex", "con", "int", "wis", "cha"], 2)
    # ... and guidance says everything it would take to make it a built one
    assert _left(game, {})["left"][0]["steps"] == [0, 1, 2, 2, 3, 3]
    for bad in ({"ratings": {"luck": 3}}, {"picks": {"kits": ["crown"]}}, {"level": 4}):
        with pytest.raises(CharSpecError):
            _sheet(game, bad)
    schema = spec_schema_of(game)
    assert set(schema["properties"]) == {"ratings", "picks"}  # no tier: that is never a spec's
    assert schema["properties"]["picks"]["properties"]["kits"]["items"]["enum"] == [
        "soldier",
        "wanderer",
    ]


def test_a_budget_is_counted_by_the_ruleset() -> None:
    budget = {"choice": "budget", "points": 4, "cost": [1, 1, 1, 2, 3], "caps": {"max": 4}}
    game = _game(_with(CLASSIC, creation=[budget], ready_made=[]))
    sheet = _sheet(game, {"ratings": {"str": 4, "dex": 3}})  # 3 for str (1 + 2), 1 for dex
    assert sheet["ratings"]["str"] == 4 and sheet["ratings"]["dex"] == 3
    assert _left(game, {"ratings": {"str": 4}}) == {
        "left": [{"choice": "budget", "points": 1}],
        "complete": False,
    }
    _sheet(game, {"ratings": {"str": 4}})  # leaving a point unspent is allowed
    low = _sheet(game, {"ratings": {"str": 4, "dex": 3, "int": 1, "cha": 1}})  # two sold back
    assert low["ratings"]["int"] == 1
    with pytest.raises(CharSpecError, match="points spent of 4"):
        _sheet(game, {"ratings": {"str": 4, "dex": 4}})
    with pytest.raises(CharSpecError, match="from 0 to 4 here"):
        _sheet(game, {"ratings": {"str": 5}})


def test_a_rolled_character_is_the_seeds_and_the_same_every_time() -> None:
    rolled = {
        "choice": "roll",
        "dice": "3d6",
        "steps": [{"upto": 5, "step": 0}, {"upto": 8, "step": 1}, {"upto": 12, "step": 2},
                  {"upto": 15, "step": 3}, {"upto": 17, "step": 4}, {"upto": 18, "step": 5}],
    }  # fmt: skip
    game = _game(_with(CLASSIC, creation=[rolled], ready_made=[]))
    one, again, other = (
        _sheet(game, {"seed": 7}),
        _sheet(game, {"seed": 7}),
        _sheet(game, {"seed": 8}),
    )
    assert one == again and one["ratings"] != other["ratings"]
    assert all(0 <= s <= 5 for s in one["ratings"].values())
    with pytest.raises(CharSpecError, match="the dice set the ratings"):
        _sheet(game, {"seed": 7, "ratings": {"str": 5}})
    assert _left(game, {}) == {
        "left": [{"choice": "roll", "dice": "3d6"}],
        "complete": False,
    }
    assert "seed" in spec_schema_of(game)["properties"]


def test_a_foe_takes_the_tier_its_danger_word_picks_and_a_spec_cant_ask_for_one() -> None:
    game = _game(CLASSIC)
    brute = _sheet(game, threat="strong")
    assert set(brute["ratings"].values()) == {3} and brute["tracks"]["hp"]["max"] == 14
    assert _sheet(game, threat="deadly")["tracks"]["hp"] == {"value": 30, "min": 0, "max": 30}
    assert _sheet(game, threat="average")["tracks"]["hp"]["max"] == 10  # no tier claims it
    with pytest.raises(CharSpecError):  # or a player would build a boss (review)
        _sheet(game, {"tier": "boss"})


# --- checks ---


def test_a_checks_effects_land_and_a_track_at_its_end_wears_its_tag() -> None:
    game = _game(FEELINGS)
    ratings = {"anger": 3, "fear": 2, "joy": 2, "sadness": 1, "disgust": 1, "surprise": 0}
    sheet = _sheet(game, {"ratings": ratings})
    fail = _seed_for(game, sheet, "lash_out", "fail")
    after = _check(game, sheet, "lash_out", fail).sheet
    assert after["tracks"]["composure"]["value"] == 4 and after["tracks"]["growth"]["value"] == 1
    ok = _check(game, sheet, "lash_out", _seed_for(game, sheet, "lash_out", "success"))
    assert ok.sheet is None  # nothing in the definition for that band: the sheet is as it was
    assert _check(game, sheet, "slip_away", 3).sheet is None  # an action with no effects at all

    low = deepcopy(sheet)
    low["tracks"]["composure"]["value"] = 1
    spent = _check(game, low, "lash_out", _seed_for(game, low, "lash_out", "cost")).sheet
    assert spent["tracks"]["composure"]["value"] == 0 and spent["tags"] == ["overwhelmed"]
    # the tag's modifier now counts: every rating a step lower
    assert _check(game, spent, "lash_out", 0).player_view["step"] == 2
    assert _check(game, sheet, "lash_out", 0).player_view["step"] == 3
    # a day's rest renews the track, and the tag goes with it
    rested = game.downtime(spent, 1)
    assert rested["tracks"]["composure"]["value"] == 5 and rested["tags"] == []
    assert game.downtime(rested, 1) is None


def test_a_full_advance_track_opens_a_choice_the_player_answers() -> None:
    game = _game(FEELINGS)
    sheet = _sheet(game, {"ratings": {"anger": 3, "fear": 2, "joy": 2, "sadness": 1,
                                     "disgust": 1, "surprise": 0}})  # fmt: skip
    sheet["tracks"]["growth"]["value"] = 4
    grown = _check(game, sheet, "lash_out", _seed_for(game, sheet, "lash_out", "fail")).sheet
    assert grown["tracks"]["growth"]["value"] == 5 and grown["pending"] == ["advance"]
    (choice,) = pending_choices(game, grown)
    assert choice.id == "advance" and "1 to spend" in choice.prompt
    assert {"rating": "anger", "label": "Anger", "step": 3, "cost": 1} in choice.options
    for bad in ({"ratings": {"anger": 2}}, {"ratings": {"luck": 1}}, {"ratings": {}}, {"x": 1}):
        with pytest.raises(CharSpecError):
            answer_choice(game, grown, "advance", bad)
    after = answer_choice(game, grown, "advance", {"ratings": {"anger": 1}})
    assert after["ratings"]["anger"] == 4 and after["pending"] == []
    assert after["tracks"]["growth"]["value"] == 0  # the definition's `then`
    assert pending_choices(game, after) == []


def test_an_action_with_a_cost_is_paid_for_or_fails_unrolled() -> None:
    focus = {"key": "focus", "min": 0, "max": 2, "start": "max"}
    spell = {"key": "weave", "uses": ["int"], "cost": {"track": "focus", "by": 1}}
    config = _with(CLASSIC, tracks=[*CLASSIC["definition"]["tracks"], focus],
                   actions=[*CLASSIC["definition"]["actions"], spell])  # fmt: skip
    game = _game(config)
    sheet = _sheet(game)
    once = _check(game, sheet, "weave", 1).sheet
    twice = _check(game, once, "weave", 1).sheet
    assert once["tracks"]["focus"]["value"] == 1 and twice["tracks"]["focus"]["value"] == 0
    dry = _check(game, twice, "weave", 1)
    assert dry.outcome == "fail" and dry.sheet is None and dry.player_view["unpaid"] is True


def test_a_pushed_pool_is_paid_for_on_its_track() -> None:
    config = {**FEELINGS, "resolver": {"kind": "pool", "push": {"track": "composure", "by": 2}}}
    game = _game(config)
    sheet = _sheet(game)
    pushed = next(
        r for r in (_check(game, sheet, "slip_away", s) for s in range(300))
        if r.player_view["pushed"]
    )  # fmt: skip
    assert pushed.sheet["tracks"]["composure"]["value"] == 3 and "pushed" in pushed.trace
    plain = next(
        r for r in (_check(game, sheet, "slip_away", s) for s in range(300))
        if not r.player_view["pushed"]
    )  # fmt: skip
    assert plain.sheet is None


# --- fights ---


def _fighters(game: Any, *, armored: bool = False) -> list[Combatant]:
    armor = [Holding(item_id="i:1", name="mail", data={"tags": ["armor"]})] if armored else []
    return [
        Combatant(actor_id="a:hero", team="aggressor", sheet=_sheet(game, _HERO), is_pc=True),
        Combatant(
            actor_id="a:foe", team="defender", sheet=_sheet(game, threat="weak"), holdings=armor
        ),
    ]


def test_a_fight_runs_to_its_end_and_replays_from_its_seed() -> None:
    game = _game(CLASSIC)
    events, outcome = run_encounter(game, _fighters(game), Rng(4), encounter_id="e")
    again, same = run_encounter(game, _fighters(game), Rng(4), encounter_id="e")
    assert [e.payload for e in events] == [e.payload for e in again] and outcome == same
    assert outcome.winner_team in ("aggressor", "defender")
    loser = "a:foe" if outcome.winner_team == "aggressor" else "a:hero"
    assert outcome.out_of_fight == [loser]
    final = {e.payload["actor_id"]: e.payload["sheet"] for e in events
             if e.event_type == "SheetUpdated"}  # fmt: skip
    assert final[loser]["tracks"]["hp"]["value"] == 0
    # the award goes to a player character still standing, and to nobody else
    won = next(s for s in range(50)
               if run_encounter(game, _fighters(game), Rng(s), encounter_id="e")[1].winner_team
               == "aggressor")  # fmt: skip
    events, _ = run_encounter(game, _fighters(game), Rng(won), encounter_id="e")
    final = {e.payload["actor_id"]: e.payload["sheet"] for e in events
             if e.event_type == "SheetUpdated"}  # fmt: skip
    assert final["a:hero"]["tracks"]["xp"]["value"] == 1
    assert final["a:foe"]["tracks"]["xp"]["value"] == 0


def test_turn_order_follows_the_rating_and_what_a_foe_holds_counts_against_you() -> None:
    game = _game(CLASSIC)
    state = game.start_encounter(
        EncounterCtx(encounter_id="e", combatants=_fighters(game, armored=True)), Rng(0)
    )
    assert game.current_actor(state) == "a:hero"  # dex 2 against the minion's 1
    kinds = [a.kind for a in game.legal_actions(state, "a:hero")]
    assert kinds == ["strike.str", "strike.dex", "retreat", "hold"]
    strike = Action(kind="strike.str", actor_id="a:hero", target_id="a:foe")
    _, effects = game.resolve_action(state, strike, Rng(1))
    assert effects[0].payload["step"] == 2  # strength 3, a step lower against armor
    bare = game.start_encounter(EncounterCtx(encounter_id="e", combatants=_fighters(game)), Rng(0))
    _, effects = game.resolve_action(bare, strike, Rng(1))
    assert effects[0].payload["step"] == 3
    with pytest.raises(ValueError, match="needs a target"):
        game.resolve_action(state, Action(kind="strike.str", actor_id="a:hero"), Rng(1))
    with pytest.raises(ValueError, match="no action of this game's fights"):
        game.resolve_action(state, Action(kind="persuade", actor_id="a:hero"), Rng(1))


def test_leaving_and_joining_a_fight() -> None:
    game = _game(CLASSIC)
    start = game.start_encounter(EncounterCtx(encounter_id="e", combatants=_fighters(game)), Rng(0))
    retreat = Action(kind="retreat", actor_id="a:hero")
    away = next(
        st for st, effects in (game.resolve_action(start, retreat, Rng(s)) for s in range(100))
        if any(e.kind == "fled" for e in effects)
    )  # fmt: skip
    outcome = game.is_over(away)
    assert outcome is not None and outcome.fled == ["a:hero"] and outcome.out_of_fight == []
    assert outcome.winner_team == "defender" and standing(game, away) == {"a:foe"}

    late = Combatant(actor_id="a:late", team="aggressor", sheet=_sheet(game, _HERO), is_pc=True)
    joined = join_encounter(game, start, late, Rng(0))
    assert joined is not None and standing(game, joined) == {"a:hero", "a:foe", "a:late"}
    assert game.current_actor(joined) == game.current_actor(start)
    acted = []
    for _ in range(3):
        who = game.current_actor(joined)
        acted.append(who)
        joined, _ = game.resolve_action(joined, Action(kind="hold", actor_id=who), Rng(0))
    assert sorted(acted) == ["a:foe", "a:hero", "a:late"]


def test_a_simultaneous_round_lands_all_at_once() -> None:
    config = _with(CLASSIC, encounter={"by": "simultaneous"})
    game = _game(config)
    fighters = _fighters(game)
    for c in fighters:  # both one good hit from out
        c.sheet["tracks"]["hp"]["value"] = 1
    start = game.start_encounter(EncounterCtx(encounter_id="e", combatants=fighters), Rng(0))
    for seed in range(400):
        rng, state = Rng(seed), start
        first = game.current_actor(state)
        other = "a:foe" if first == "a:hero" else "a:hero"
        state, effects = game.resolve_action(
            state, Action(kind="strike.str", actor_id=first, target_id=other), rng
        )
        assert effects == [] and game.current_actor(state) == other  # nothing until all commit
        state, effects = game.resolve_action(
            state, Action(kind="strike.str", actor_id=other, target_id=first), rng
        )
        outcome = game.is_over(state)
        if outcome is not None and outcome.winner_team is None:
            assert sorted(outcome.out_of_fight) == ["a:foe", "a:hero"]  # each downed the other
            return
    raise AssertionError("no round in 400 seeds had both land")


# --- a campaign on a definition, through the engine ---


class _Narrator:
    async def stream(self, req: CompletionRequest) -> AsyncIterator[str]:
        yield "The hall goes quiet."

    async def complete(self, req: CompletionRequest) -> str:
        return '{"actors": [], "claims": []}'

    async def embed(self, texts: list[str]) -> list[list[float]]:
        return [hashing_embedding(t) for t in texts]


async def _campaign(store: PostgresEventStore, config: dict[str, Any], **kw: Any) -> Any:
    world = await store.create_world(f"Comp-{new_id()}")
    return await start_campaign(
        store,
        world.world_id,
        world.main_branch_id,
        participant_id="p1",
        new_pc_name="Ada",
        ruleset_id="uro-composable",
        ruleset_config=config,
        seed=3,
        **kw,
    )


async def test_a_campaign_plays_a_definition_from_creation_to_a_fight(
    store: PostgresEventStore,
) -> None:
    c = await _campaign(store, CLASSIC, spec=_HERO, encounters="turns")
    game = await registry.resolve_for_campaign(store, c)
    assert game.id == "uro-composable" and game.d.id == "classic-six"  # pinned on the campaign
    engine = Engine(store, ProviderRouter(bindings={}, default=_Narrator()), ruleset=game)
    mine = await own_character(store, c, "p1")
    assert mine.sheet is not None and mine.sheet["ratings"]["str"] == 3
    assert sorted(h["name"] for h in mine.holdings) == ["mail shirt", "shield", "sword"]

    talk = BeatPlan(
        triggers=["change_disposition"], mechanics=[PlanMechanic(affordance="persuade")]
    )
    beat = await engine.run_beat(c, "p1", "I talk the guard round", plan=talk)
    (check,) = beat.outcomes
    assert check.affordance == "persuade" and check.outcome in ("fail", "success", "great")
    assert check.player_view is not None and check.player_view["rating"] == "cha"

    await store.append_beat(
        c.branch_id, [actor_created(actor_id="a:brute", name="Brute", threat="weak")]
    )
    attack = BeatPlan(
        triggers=["violence"], mechanics=[PlanMechanic(affordance="strike.str", target="a:brute")]
    )
    wait = (await engine.run_beat(c, "p1", "I attack the brute", plan=attack)).encounter
    assert wait is not None and wait.participant_id == "p1"
    foe = await store.get_sheet(c.branch_id, "a:brute")
    assert foe is not None and foe["tracks"]["hp"]["max"] == 4  # the tier its danger word picks
    for _ in range(60):
        if wait is None:
            break
        spec = wait.legal_actions[0]
        choice = TurnChoice(kind=spec.kind, target_id=spec.targets[0] if spec.targets else None)
        wait = (await engine.run_beat(c, "p1", spec.kind, action=choice)).encounter
    assert wait is None and await store.open_encounters(c.branch_id) == []


async def test_a_preview_says_what_is_left_and_a_rebuild_swaps_the_kit(
    store: PostgresEventStore,
) -> None:
    c = await _campaign(store, CLASSIC, spec=_HERO)
    half = await preview_character(
        store, branch_id=c.branch_id, campaign=c, spec={"ratings": {"str": 3}}
    )
    assert half.ok is False and half.guidance is not None
    assert half.guidance["left"][0] == {"choice": "array", "steps": [0, 1, 2, 2, 3]}
    whole = await preview_character(store, branch_id=c.branch_id, campaign=c, spec=_HERO)
    assert whole.ok and whole.guidance is not None
    assert (whole.guidance["left"], whole.guidance["complete"]) == ([], True)
    assert whole.guidance["ratings"]["str"]["reads"] == "+6"  # d20: 2 x step 3

    other = {**_HERO, "picks": {"kits": ["wanderer"]}}
    rebuilt = await rebuild_character(store, c, "p1", spec=other)
    assert sorted(h["name"] for h in rebuilt.holdings) == ["bedroll", "lantern", "staff"]
    # a ruleset that says nothing about guidance previews as before
    world = await store.create_world(f"Basic-{new_id()}")
    plain = await preview_character(store, branch_id=world.main_branch_id, spec={})
    assert plain.ok and plain.guidance is None


async def test_growing_is_answered_through_the_characters_own_choices(
    store: PostgresEventStore,
) -> None:
    c = await _campaign(store, FEELINGS, spec={"ratings": {"anger": 3, "fear": 2, "joy": 2,
                                                             "sadness": 1, "disgust": 1,
                                                             "surprise": 0}})  # fmt: skip
    game = await registry.resolve_for_campaign(store, c)
    pc = await store.pc_for_participant(c.campaign_id, "p1")
    assert pc is not None
    sheet = await store.get_sheet(c.branch_id, pc)
    assert sheet is not None
    full = game.progression(sheet, type("A", (), {"data": {"adjust": {"growth": 5}}})())
    from uro_core.domain.events import sheet_updated

    await store.append_beat(
        c.branch_id, [sheet_updated(actor_id=pc, sheet=full, ruleset_id=game.id)]
    )
    mine = await own_character(store, c, "p1")
    assert [ch.id for ch in mine.choices] == ["advance"]
    after = await answer_character_choice(store, c, "p1", "advance", {"ratings": {"joy": 1}})
    assert after.sheet is not None and after.sheet["ratings"]["joy"] == 3 and after.choices == []


# --- found by the D-114 review ---


def test_an_advancement_is_answered_once_whatever_its_then_does() -> None:
    config = deepcopy(FEELINGS)
    config["definition"]["advancement"]["then"] = {"adjust": "composure", "by": -1}
    game = _game(config)
    sheet = _sheet(game)
    sheet["tracks"]["growth"]["value"] = 5
    sheet["pending"] = ["advance"]
    after = answer_choice(game, sheet, "advance", {"ratings": {"anger": 1}})
    assert after["pending"] == [] and after["tracks"]["growth"]["value"] == 0
    assert after["tracks"]["composure"]["value"] == 4  # the `then` still happened


def test_a_sheet_from_another_definition_still_reads() -> None:
    classic, feelings = _game(CLASSIC), _game(FEELINGS)
    foreign = _sheet(feelings)
    classic.downtime(foreign, 1)  # brought up to this game: it used to be a KeyError
    assert pending_choices(classic, foreign) == []
    result = _check(classic, foreign, "persuade", 1)
    assert result.outcome in ("fail", "success", "great")
    assert set(classic.progression(foreign, type("A", (), {"data": {}})())["ratings"]) == {
        "str", "dex", "con", "int", "wis", "cha"
    }  # fmt: skip


def test_a_push_is_paid_for_after_the_actions_own_cost() -> None:
    config = deepcopy(FEELINGS)
    config["resolver"] = {"kind": "pool", "push": {"track": "composure", "by": 1}}
    config["definition"]["actions"][1]["cost"] = {"track": "composure", "by": 1}  # slip_away
    game = _game(config)
    sheet = _sheet(game)
    sheet["tracks"]["composure"]["value"] = 1  # enough for the action, not for a push as well
    for seed in range(200):
        result = _check(game, sheet, "slip_away", seed)
        assert result.player_view["pushed"] is False
        assert result.sheet["tracks"]["composure"]["value"] == 0


def test_leaving_a_fight_thats_undecided_tidies_what_only_lasts_a_fight() -> None:
    config = deepcopy(CLASSIC)
    d = config["definition"]
    d["tags"] = [{"key": "staggered", "lasts": "encounter"}]
    d["tracks"].append({"key": "guard", "min": 0, "max": 2, "start": "max",
                        "renew": {"encounter": True}})  # fmt: skip
    game = _game(config)
    state = game.start_encounter(EncounterCtx(encounter_id="e", combatants=_fighters(game)), Rng(0))
    hero = state.fighters["a:hero"].sheet
    hero.tags.append("staggered")
    hero.tracks["guard"].value = 0
    assert game.sheets(state)["a:hero"]["tags"] == ["staggered"]  # as the fight has it
    left = game.leave_encounter(state, "a:hero")  # as the one leaving takes it
    assert left["tags"] == [] and left["tracks"]["guard"]["value"] == 2
    assert game.sheets(state)["a:hero"]["tags"] == ["staggered"]  # the fight's state untouched


def test_in_a_simultaneous_round_one_beaten_as_they_turn_to_go_is_out_whoever_went_first() -> None:
    for first in ("a:hero", "a:foe"):
        game = _game(_with(CLASSIC, encounter={"by": "simultaneous"}))
        fighters = _fighters(game)
        if first == "a:foe":
            fighters.reverse()
        next(c for c in fighters if c.actor_id == "a:hero").sheet["tracks"]["hp"]["value"] = 1
        start = game.start_encounter(EncounterCtx(encounter_id="e", combatants=fighters), Rng(0))
        seen = set()
        for seed in range(300):
            rng, state = Rng(seed), start
            for who in fighters:
                act = (
                    Action(kind="retreat", actor_id="a:hero")
                    if who.actor_id == "a:hero"
                    else Action(kind="strike.str", actor_id="a:foe", target_id="a:hero")
                )
                state, effects = game.resolve_action(state, act, rng)
            kinds = {e.kind for e in effects}
            hero = state.fighters["a:hero"]
            if "out" in kinds:  # struck down in the round they tried to leave
                assert not hero.fled and "fled" not in kinds
                seen.add("out")
            elif "fled" in kinds:
                assert hero.fled
                seen.add("fled")
        assert seen == {"out", "fled"}


def test_guidance_reads_each_rating_and_says_what_may_still_move() -> None:
    budget = {"choice": "budget", "points": 2, "caps": {"min": 0, "max": 3}}
    config = _with(CLASSIC, creation=[budget], ready_made=[])
    config["resolver"] = {"kind": "d20", "per_step": 1, "base": -1}  # steps 0..3 read -1..+2
    game = _game(config)
    spec = {"ratings": {"str": 3, "dex": 2, "con": 1}}  # +1 over the default 2, level, -1: spent 0
    read = creation_guidance(game, CharSpec(data=spec))
    assert read is not None and read["left"] == [{"choice": "budget", "points": 2}]
    assert read["ratings"]["str"] == {
        "step": 3,
        "word": "able",
        "reads": "+2",
        "can_raise": False,
        "can_lower": True,
    }  # fmt: skip  (at the cap)
    assert read["ratings"]["dex"]["can_raise"] is True and read["ratings"]["dex"]["reads"] == "+1"
    spent = creation_guidance(game, CharSpec(data={"ratings": {"str": 3, "dex": 3}}))
    assert spent is not None and spent["left"] == []
    assert spent["ratings"]["con"]["can_raise"] is False  # nothing left to raise it with
    assert spent["ratings"]["con"]["can_lower"] is True
    # the resolver's own reading: a d20 modifier, a 2d6 modifier, a pool's dice
    assert _check(game, _sheet(game), "persuade", 1).player_view["modifier"] == 1  # step 2 - 1
    for kind, reads in (("2d6", "+2"), ("pool", "3d6")):
        other = _game({**config, "resolver": {"kind": kind}})
        got = creation_guidance(other, CharSpec(data=spec))
        assert got is not None and got["ratings"]["str"]["reads"] == reads
    # an array is assigned, not stepped; with no rule for ratings any step on the scale goes
    assert not creation_guidance(_game(CLASSIC), CharSpec(data={}))["ratings"]["str"]["can_raise"]
    free = creation_guidance(_game(_with(CLASSIC, creation=[], ready_made=[])), CharSpec(data={}))
    assert free is not None and free["ratings"]["str"]["can_raise"] is True


# --- a pack: what a character carries, in a game that has one (D-120) ---

_PACKED = _with(
    CLASSIC,
    pack={
        "slots": [
            {"key": "hand", "label": "In hand", "fits": ["weapon", "shield"], "room": 2},
            {"key": "body", "label": "Worn", "fits": ["armor"]},
        ],
        "claim": ["weapon"],
        "room": 6,
    },
)


def _pack(sheet: dict[str, Any]) -> list[tuple[str, int, str]]:
    return [(c["name"], c["count"], c["slot"]) for c in sheet["pack"]]


def _manage(game: Any, sheet: dict[str, Any], **answer: Any) -> dict[str, Any]:
    return answer_choice(game, sheet, "pack", answer)


def test_a_game_without_a_pack_has_none() -> None:
    game = _game(CLASSIC)
    sheet = _sheet(game, _HERO)
    assert sheet["pack"] == [] and pending_choices(game, sheet) == []
    assert [h.name for h in starting_holdings(game, CharSpec(data=_HERO))] == [
        "sword",
        "mail shirt",
        "shield",
    ]
    with pytest.raises(CharSpecError):
        answer_choice(game, sheet, "pack", {"do": "add", "name": "a book"})


def test_a_pack_keeps_what_a_pick_gives_in_the_sheet_and_in_use_where_it_fits() -> None:
    game = _game(_PACKED)
    sheet = _sheet(game, _HERO)
    # the kit's things are the sheet's now, so the engine is handed nothing to hold
    assert starting_holdings(game, CharSpec(data=_HERO)) == []
    assert _pack(sheet) == [("sword", 1, ""), ("mail shirt", 1, "body"), ("shield", 1, "hand")]
    (choice,) = pending_choices(game, sheet)
    assert choice.id == "pack" and choice.standing
    by_name = {o["name"]: o for o in choice.options if "thing" in o}
    assert by_name["sword"]["ready"] == []  # it carries no tag a slot takes
    assert by_name["shield"]["slot"] == "hand" and by_name["mail shirt"]["ready"] == []
    assert choice.options[-1] == {"add": True, "kinds": ["weapon"], "wares": [], "craft": None}


def test_a_carried_thing_counts_in_the_dice_only_while_it_is_in_use() -> None:
    game = _game(_PACKED)
    # the striker is as strong as the one struck, so a step off still shows (a weak foe's strike
    # is already at the scale's floor)
    hero, foe = _sheet(game, _HERO), _sheet(game, _HERO)

    def step_against(target: dict[str, Any]) -> int:
        state = game.start_encounter(
            EncounterCtx(
                encounter_id="e",
                combatants=[
                    Combatant(actor_id="a:foe", team="aggressor", sheet=foe),
                    Combatant(actor_id="a:hero", team="defender", sheet=target, is_pc=True),
                ],
            ),
            Rng(1),
        )
        while game.current_actor(state) != "a:foe":
            state, _ = game.resolve_action(state, Action(actor_id="a:hero", kind="hold"), Rng(1))
        _, effects = game.resolve_action(
            state, Action(actor_id="a:foe", kind="strike.str", target_id="a:hero"), Rng(1)
        )
        return next(e.player_view["step"] for e in effects if e.player_view)

    worn = step_against(hero)  # mail on the body and a shield in hand: two steps off
    mail = next(c["id"] for c in hero["pack"] if c["name"] == "mail shirt")
    bare = _manage(game, hero, do="stow", thing=mail)
    assert ("mail shirt", 1, "") in _pack(bare)
    assert step_against(bare) == worn + 1
    again = next(c["id"] for c in bare["pack"] if c["name"] == "mail shirt")
    assert step_against(_manage(game, bare, do="ready", thing=again, slot="body")) == worn


def test_a_pack_is_managed_through_its_standing_choice() -> None:
    game = _game(_PACKED)
    sheet = _sheet(game, _HERO)
    sheet = _manage(game, sheet, do="add", name="a book")
    sheet = _manage(game, sheet, do="add", name="A Book", count=2)  # the same thing: more of it
    sheet = _manage(game, sheet, do="add", name="an axe", kind="weapon")
    assert _pack(sheet)[3:] == [("a book", 3, ""), ("an axe", 1, "")]
    ids = {c["name"]: c["id"] for c in sheet["pack"]}

    sheet = _manage(game, sheet, do="ready", thing=ids["an axe"], slot="hand")
    assert ("an axe", 1, "hand") in _pack(sheet)
    sheet = _manage(game, sheet, do="use", thing=ids["a book"])
    assert ("a book", 2, "") in _pack(sheet)
    sheet = _manage(game, sheet, do="drop", thing=ids["a book"])
    assert all(name != "a book" for name, _, _ in _pack(sheet))
    # the choice is still there: it is never settled
    (choice,) = pending_choices(game, sheet)
    assert choice.id == "pack"


def test_a_pack_refuses_what_its_game_does_not_allow() -> None:
    game = _game(_PACKED)
    sheet = _sheet(game, _HERO)
    ids = {c["name"]: c["id"] for c in sheet["pack"]}
    sheet = _manage(game, sheet, do="add", name="an axe", kind="weapon")
    axe = next(c["id"] for c in sheet["pack"] if c["name"] == "an axe")
    sheet = _manage(game, sheet, do="ready", thing=axe, slot="hand")  # axe and shield: full
    sheet = _manage(game, sheet, do="add", name="a spear", kind="weapon")
    spear = next(c["id"] for c in sheet["pack"] if c["name"] == "a spear")
    refused = [
        {"do": "ready", "thing": spear, "slot": "hand"},  # two hands, both taken
        {"do": "ready", "thing": spear, "slot": "body"},  # a spear isn't worn
        {"do": "ready", "thing": ids["sword"], "slot": "hand"},  # no tag a slot takes
        {"do": "ready", "thing": "p99", "slot": "hand"},
        {"do": "ready", "thing": spear, "slot": "belt"},
        {"do": "add", "name": "plate", "kind": "armor"},  # not a kind a player may claim here
        {"do": "add", "name": ""},
        {"do": "add", "name": "coins", "count": 0},
        {"do": "use", "thing": spear, "count": 2},  # there is one
        {"do": "wave", "thing": spear},
        {"do": "stow", "thing": spear, "slot": "hand"},
    ]
    for bad in refused:
        with pytest.raises(CharSpecError):
            _manage(game, sheet, **bad)
    # six different things fit, and no more
    sheet = _manage(game, sheet, do="add", name="a rope")
    assert len(sheet["pack"]) == 6
    with pytest.raises(CharSpecError):
        _manage(game, sheet, do="add", name="a lantern")
    assert _manage(game, sheet, do="add", name="A ROPE")["pack"][-1]["count"] == 2


def test_one_of_a_stack_goes_into_use_and_comes_back_to_it() -> None:
    game = _game(_PACKED)
    sheet = _manage(game, _sheet(game, _HERO), do="add", name="a dagger", kind="weapon", count=3)
    daggers = next(c["id"] for c in sheet["pack"] if c["name"] == "a dagger")
    sheet = _manage(game, sheet, do="ready", thing=daggers, slot="hand")
    assert ("a dagger", 2, "") in _pack(sheet) and ("a dagger", 1, "hand") in _pack(sheet)
    held = next(c["id"] for c in sheet["pack"] if c["name"] == "a dagger" and c["slot"])
    sheet = _manage(game, sheet, do="stow", thing=held)
    assert [p for p in _pack(sheet) if p[0] == "a dagger"] == [("a dagger", 3, "")]


def test_a_pack_with_no_slots_counts_everything_carried_and_a_lost_slot_holds_nothing() -> None:
    loose = _game(_with(CLASSIC, pack={}))
    sheet = _sheet(loose, _HERO)
    assert _pack(sheet) == [("sword", 1, ""), ("mail shirt", 1, ""), ("shield", 1, "")]
    worn = _game(_PACKED)
    kept = _sheet(worn, _HERO)
    # the same sheet read under a game whose pack lost its slots: nothing is in one
    assert all(c["slot"] == "" for c in answer_choice(loose, kept, "pack", {
        "do": "add", "name": "a book"})["pack"])  # fmt: skip


def test_pack_settings_must_hold_together() -> None:
    twice = {"slots": [{"key": "hand", "fits": ["weapon"]}, {"key": "hand", "fits": ["shield"]}]}
    for bad in (twice, {"slots": [{"key": "hand", "fits": []}]}, {"room": 0}, {"bag": True}):
        with pytest.raises(ValueError):
            _game(_with(CLASSIC, pack=bad))


# --- wares, and a thing's own words and modifiers (D-121) ---

_WARES = _with(
    CLASSIC,
    pack={
        "slots": [{"key": "hand", "fits": ["weapon", "charm"], "room": 2}],
        "claim": ["weapon", "charm"],
        "craft": {"step": 1, "count": 1},
        "wares": [
            {
                "key": "salve",
                "name": "healing salve",
                "describes": "A clay jar of grey paste.",
                "use": [{"adjust": "hp", "by": 4}],
            },
            {
                "key": "fine_blade",
                "name": "a fine blade",
                "tags": ["weapon"],
                "modifiers": [{"applies_to": ["strike"], "change": {"step": 1}}],
            },
        ],
    },
)


def _strike_step(game: Any, sheet: dict[str, Any]) -> int:
    return _check(game, sheet, "strike.str", 1).player_view["step"]


def test_a_ware_is_a_thing_the_game_knows_with_its_words_and_what_it_does() -> None:
    game = _game(_WARES)
    sheet = _sheet(game, _HERO)
    bare = _strike_step(game, sheet)
    sheet = _manage(game, sheet, do="add", ware="fine_blade")
    blade = next(c for c in sheet["pack"] if c["ware"] == "fine_blade")
    assert (blade["name"], blade["tags"], blade["slot"]) == ("a fine blade", ["weapon"], "")
    assert _strike_step(game, sheet) == bare  # packed away, it does nothing
    sheet = _manage(game, sheet, do="ready", thing=blade["id"], slot="hand")
    assert _strike_step(game, sheet) == bare + 1
    (choice,) = pending_choices(game, sheet)
    assert choice.options[-1]["wares"] == ["salve", "fine_blade"]
    assert choice.options[-1]["craft"] == {"step": 1, "count": 1, "use": False, "acts": 0}


def test_using_a_ware_does_what_it_says_and_uses_it_up() -> None:
    game = _game(_WARES)
    sheet = _sheet(game, _HERO)
    sheet["tracks"]["hp"]["value"] = 3
    sheet = _manage(game, sheet, do="add", ware="salve", count=2)
    salve = next(c for c in sheet["pack"] if c["ware"] == "salve")
    assert salve["text"] == "A clay jar of grey paste." and salve["count"] == 2
    sheet = _manage(game, sheet, do="use", thing=salve["id"])
    assert sheet["tracks"]["hp"]["value"] == 7
    sheet = _manage(game, sheet, do="use", thing=salve["id"])
    assert sheet["tracks"]["hp"]["value"] == 11
    assert all(c["ware"] != "salve" for c in sheet["pack"])


def test_a_thing_a_player_adds_may_carry_words_and_a_modifier_within_the_games_craft() -> None:
    game = _game(_WARES)
    sheet = _sheet(game, _HERO)
    bare = _strike_step(game, sheet)
    ring = {"applies_to": ["strike"], "change": {"step": 1}}
    sheet = _manage(
        game, sheet, do="add", name="a salt-eaten ring", kind="charm",
        text="Cold, whatever the weather.", does=["Your strikes are a step better."],
        modifiers=[ring],
    )  # fmt: skip
    thing = sheet["pack"][-1]
    assert thing["text"] == "Cold, whatever the weather." and thing["does"]
    sheet = _manage(game, sheet, do="ready", thing=thing["id"], slot="hand")
    assert _strike_step(game, sheet) == bare + 1
    # a thing with a modifier of its own is one of a kind: another is another thing
    sheet = _manage(game, sheet, do="add", name="a salt-eaten ring", kind="charm", modifiers=[ring])
    assert sum(1 for c in sheet["pack"] if c["name"] == "a salt-eaten ring") == 2
    # its words can be changed, and nothing else by describing it
    sheet = _manage(game, sheet, do="describe", thing=thing["id"], text="Warm now.")
    assert next(c for c in sheet["pack"] if c["id"] == thing["id"])["text"] == "Warm now."

    too_much = [
        [{"applies_to": ["strike"], "change": {"step": 2}}],  # past the game's step
        [ring, ring],  # more than the game allows
        [{"applies_to": "all", "change": {"step": 1}}],  # must name what it applies to
        [{"applies_to": ["strike"], "change": {"band": 1}}],  # a band is not a step
        [{"applies_to": ["nope"], "change": {"step": 1}}],
        [{"applies_to": ["strike"], "change": {"step": 1}, "when": {"has": ["x"]}}],
        "strong",
    ]
    for bad in too_much:
        with pytest.raises(CharSpecError):
            _manage(game, sheet, do="add", name="a cheat", modifiers=bad)
    with pytest.raises(CharSpecError):  # a ware's kind is the ware's own
        _manage(game, sheet, do="add", ware="salve", kind="weapon")
    with pytest.raises(CharSpecError):
        _manage(game, sheet, do="add", ware="nope")
    with pytest.raises(CharSpecError):
        _manage(game, sheet, do="describe", thing=thing["id"], does=["x"] * 5)
    plain = _game(_PACKED)  # a game with no craft: a thing added does only what its kind does
    with pytest.raises(CharSpecError):
        _manage(plain, _sheet(plain, _HERO), do="add", name="a ring", modifiers=[ring])


def test_a_pick_may_give_wares_and_ware_settings_must_hold_together() -> None:
    config = deepcopy(_WARES)
    config["definition"]["lists"]["kits"][0]["wares"] = ["salve", "fine_blade"]
    sheet = _sheet(_game(config), _HERO)
    given = {c["ware"]: c["slot"] for c in sheet["pack"] if c["ware"]}
    assert given == {"salve": "", "fine_blade": "hand"}
    bad_packs = [
        {"wares": [{"key": "a", "name": "a"}, {"key": "a", "name": "b"}]},
        {"wares": [{"key": "a", "name": "a", "use": [{"adjust": "hp", "by": "1d6"}]}]},
        {"wares": [{"key": "a", "name": "a", "use": [{"adjust": "nope", "by": 1}]}]},
        {
            "wares": [
                {
                    "key": "a",
                    "name": "a",
                    "modifiers": [{"applies_to": ["nope"], "change": {"step": 1}}],
                }
            ]
        },
        {"craft": {"step": 9}},
    ]
    for bad in bad_packs:
        with pytest.raises(ValueError):
            _game(_with(CLASSIC, pack=bad))
    unknown = deepcopy(_WARES)
    unknown["definition"]["lists"]["kits"][0]["wares"] = ["ghost"]
    with pytest.raises(ValueError):
        _game(unknown)


# --- things that are used: lending, charges, a move in a fight, weight (D-123, D-124, D-125) ---

_STRIKE_UP = {"applies_to": ["strike"], "change": {"step": 2}}
_THINGS = _with(
    CLASSIC,
    tags=[{"key": "burdened"}, {"key": "marked"}],
    modifiers=[{"when": {"has": ["burdened"]}, "change": {"step": -1}}],
    encounter={"by": "dex", "award": {"adjust": "xp", "by": 1}, "acts": 2},
    pack={
        "slots": [{"key": "hand", "fits": ["weapon", "charm"], "room": 3}],
        "claim": ["weapon", "charm"],
        "craft": {"step": 5, "count": 2, "use": True, "acts": 2},
        "load": {"limit": {"base": 2, "per": {"rating": "str", "times": 1}}, "over": "burdened"},
        "wares": [
            {"key": "salve", "name": "healing salve", "use": [{"adjust": "hp", "by": 4}],
             "weight": 1},
            {"key": "draught", "name": "a keen draught",
             "use": [{"lend": [_STRIKE_UP], "lasts": "check", "label": "Keen"}]},
            {"key": "oil", "name": "blade oil",
             "use": [{"lend": [_STRIKE_UP], "lasts": "encounter"}]},
            {"key": "tonic", "name": "a week's tonic", "use": [{"lend": [_STRIKE_UP], "lasts": 7}]},
            {"key": "wand", "name": "a wand of mending", "tags": ["charm"],
             "use": [{"adjust": "hp", "by": 1}],
             "charges": {"max": 2, "renew": {"downtime_days": 1, "encounter": True}}},
            {"key": "firepot", "name": "a firepot",
             "use": [{"adjust": "hp", "by": "-2d6", "who": "target"},
                     {"tag": "marked", "who": "target"}]},
            {"key": "boots", "name": "quick boots", "tags": ["charm"], "acts": 1},
        ],
    },
)  # fmt: skip


def _thing(sheet: dict[str, Any], name: str) -> dict[str, Any]:
    return next(c for c in sheet["pack"] if c["name"] == name)


def _carrying(game: Any, *wares: str) -> dict[str, Any]:
    sheet = _sheet(game, _HERO)
    for ware in wares:
        sheet = _manage(game, sheet, do="add", ware=ware)
    return sheet


def test_using_a_thing_lends_its_user_something_for_one_check_a_fight_or_days() -> None:
    game = _game(_THINGS)
    sheet = _carrying(game, "draught", "oil", "tonic")
    bare = _strike_step(game, sheet)
    sheet = _manage(game, sheet, do="use", thing=_thing(sheet, "a keen draught")["id"])
    assert [(x["name"], x["lasts"], x["label"]) for x in sheet["lent"]] == [
        ("a keen draught", "check", "Keen")
    ]
    assert all(c["name"] != "a keen draught" for c in sheet["pack"])  # it was used up
    # a check it doesn't apply to leaves it; the first it applies to has it, and takes it
    other = _check(game, sheet, "persuade", 1)
    assert other.sheet is None or other.sheet["lent"]
    struck = _check(game, sheet, "strike.str", 1)
    assert struck.player_view["step"] == bare + 2 and struck.sheet["lent"] == []
    sheet = struck.sheet

    sheet = _manage(game, sheet, do="use", thing=_thing(sheet, "blade oil")["id"])
    sheet = _manage(game, sheet, do="use", thing=_thing(sheet, "a week's tonic")["id"])
    after = _check(game, sheet, "strike.str", 1)
    assert after.player_view["step"] == bare + 4 and after.sheet is None  # both still lent
    # a fight's end takes back what lasts a fight; days of rest what lasts that long
    start = game.start_encounter(
        EncounterCtx(
            encounter_id="e",
            combatants=[
                Combatant(actor_id="a:hero", team="aggressor", sheet=sheet, is_pc=True),
                Combatant(actor_id="a:foe", team="defender", sheet=_sheet(game, threat="weak")),
            ],
        ),
        Rng(0),
    )
    left = game.leave_encounter(start, "a:hero")
    assert [x["name"] for x in left["lent"]] == ["a week's tonic"]
    assert game.downtime(left, 6)["lent"] if game.downtime(left, 6) else left["lent"]
    assert game.downtime(left, 7)["lent"] == []


def test_a_thing_with_charges_is_used_without_being_used_up_and_gets_them_back() -> None:
    game = _game(_THINGS)
    sheet = _carrying(game, "wand", "wand")
    wands = [c for c in sheet["pack"] if c["ware"] == "wand"]
    assert len(wands) == 2 and all(c["charges"]["value"] == 2 for c in wands)  # never a stack
    with pytest.raises(CharSpecError):
        _manage(game, sheet, do="add", ware="wand", count=2)
    sheet["tracks"]["hp"]["value"] = 1
    wand = wands[0]["id"]
    sheet = _manage(game, sheet, do="use", thing=wand, count=2)
    used = next(c for c in sheet["pack"] if c["id"] == wand)
    assert sheet["tracks"]["hp"]["value"] == 3 and used["count"] == 1
    assert used["charges"]["value"] == 0
    with pytest.raises(CharSpecError):
        _manage(game, sheet, do="use", thing=wand)
    (choice,) = pending_choices(game, sheet)
    usable = {o["thing"]: o["usable"] for o in choice.options if o.get("ware") == "wand"}
    assert usable == {wand: False, wands[1]["id"]: True}
    rested = game.downtime(sheet, 1)
    assert next(c for c in rested["pack"] if c["id"] == wand)["charges"]["value"] == 2


def test_a_thing_a_player_makes_may_have_a_use_charges_and_acts_within_the_games_craft() -> None:
    game = _game(_THINGS)
    sheet = _sheet(game, _HERO)
    eye = {
        "do": "add", "name": "an eye of brass", "kind": "charm", "weight": 1,
        "labels": {"rarity": "rare"},
        "modifiers": [{"applies_to": ["wis"], "change": {"step": 2}}],
        "use": [{"lend": [{"applies_to": ["wis"], "change": {"step": 5}}], "lasts": "check"}],
        "charges": {"max": 1, "renew": {"downtime_days": 1}},
        "acts": 2,
    }  # fmt: skip
    sheet = _manage(game, sheet, **eye)
    made = _thing(sheet, "an eye of brass")
    renew = {"downtime_days": 1, "encounter": False}
    assert made["charges"] == {"value": 1, "max": 1, "renew": renew}
    assert (made["acts"], made["weight"], made["labels"]) == (2, 1, {"rarity": "rare"})
    bare = _check(game, sheet, "notice.wis", 1).player_view["step"]
    sheet = _manage(game, sheet, do="ready", thing=made["id"], slot="hand")
    assert _check(game, sheet, "notice.wis", 1).player_view["step"] == min(5, bare + 2)
    sheet = _manage(game, sheet, do="use", thing=made["id"])
    assert sheet["lent"][0]["modifiers"][0]["change"]["step"] == 5
    assert _thing(sheet, "an eye of brass")["charges"]["value"] == 0  # used, and still theirs
    (choice,) = pending_choices(game, sheet)
    shown = next(o for o in choice.options if o.get("thing") == made["id"])
    assert shown["modifiers"] and shown["use"] and shown["usable"] is False

    # what it does can be set again, and only within the game's craft
    sheet = _manage(game, sheet, do="craft", thing=made["id"], modifiers=[], acts=0, kind=None)
    plain = _thing(sheet, "an eye of brass")
    assert (plain["modifiers"], plain["acts"], plain["tags"], plain["slot"]) == ([], 0, [], "")
    assert plain["use"]  # what the answer didn't name stays
    refused = [
        {"do": "craft", "thing": plain["id"], "acts": 3},
        {"do": "craft", "thing": plain["id"], "use": []},  # charges with no use
        {"do": "craft", "thing": plain["id"], "use": [{"adjust": "nope", "by": 1}]},
        {"do": "craft", "thing": plain["id"], "use": [{"adjust": "hp", "by": "1d6"}]},
        {"do": "craft", "thing": plain["id"], "use": [{"tag": "nope"}]},
        {"do": "craft", "thing": plain["id"], "kind": "armor"},
        {"do": "craft", "thing": plain["id"], "weight": -1},
        {"do": "craft", "thing": plain["id"],
         "use": [{"lend": [{"applies_to": "all", "change": {"step": 1}}]}]},
        {"do": "add", "name": "x", "charges": {"max": 2}},  # charges with no use
        {"do": "add", "name": "x", "labels": {"a": "b" * 81}},
        {"do": "add", "ware": "salve", "acts": 1},  # a ware does what the game says
    ]  # fmt: skip
    for bad in refused:
        with pytest.raises(CharSpecError):
            _manage(game, sheet, **bad)
    with pytest.raises(CharSpecError):  # nor may a ware be made over
        salved = _manage(game, sheet, do="add", ware="salve")
        _manage(game, salved, do="craft", thing=_thing(salved, "healing salve")["id"], acts=1)
    closed = _game(_WARES)  # a game whose craft allows no use and no acts
    for bad in ({"use": [{"adjust": "hp", "by": 1}]}, {"acts": 1}):
        with pytest.raises(CharSpecError):
            _manage(closed, _sheet(closed, _HERO), do="add", name="x", **bad)


def _fight(game: Any, hero: dict[str, Any]) -> Any:
    return game.start_encounter(
        EncounterCtx(
            encounter_id="e",
            combatants=[
                Combatant(actor_id="a:hero", team="aggressor", sheet=hero, is_pc=True),
                Combatant(actor_id="a:foe", team="defender", sheet=_sheet(game, threat="strong")),
            ],
        ),
        Rng(0),
    )


def test_a_turn_has_as_many_acts_as_the_game_and_what_is_in_use_give() -> None:
    game = _game(_THINGS)
    hero = _carrying(game, "boots")
    strike = Action(kind="strike.str", actor_id="a:hero", target_id="a:foe")

    def acts_of(sheet: dict[str, Any], last: Action = strike) -> int:
        state, n = _fight(game, sheet), 0
        while game.current_actor(state) != "a:hero":
            state, _ = game.resolve_action(state, game.npc_action(state, "a:foe", Rng(1)), Rng(1))
        while game.current_actor(state) == "a:hero" and n < 9:
            state, _ = game.resolve_action(state, last, Rng(1))
            n += 1
        return n

    assert acts_of(hero) == 2  # the game's two; the boots are packed away
    worn = _manage(game, hero, do="ready", thing=_thing(hero, "quick boots")["id"], slot="hand")
    assert acts_of(worn) == 3
    # D-135: the turn says how many it has and how many are left, to whoever asks
    state = _fight(game, worn)
    while game.current_actor(state) != "a:hero":
        state, _ = game.resolve_action(state, game.npc_action(state, "a:foe", Rng(1)), Rng(1))
    assert turn_acts(game, state, "a:hero") == {"left": 3, "of": 3}
    assert turn_acts(game, state, "a:foe") == {"left": 2, "of": 2}  # not its turn: all of them
    state, _ = game.resolve_action(state, strike, Rng(1))
    assert turn_acts(game, state, "a:hero") == {"left": 2, "of": 3}
    assert turn_acts(object(), state, "a:hero") is None  # a ruleset that says nothing
    assert acts_of(worn, Action(kind="hold", actor_id="a:hero")) == 1  # holding passes the turn
    one = _game(_WARES)  # a game that says nothing: one act a turn, as before
    state = _fight(one, _sheet(one, _HERO))
    first = one.current_actor(state)
    state, _ = one.resolve_action(state, one.npc_action(state, first, Rng(1)), Rng(1))
    assert one.current_actor(state) != first


def test_a_carried_thing_with_a_use_is_a_move_in_a_fight() -> None:
    game = _game(_THINGS)
    hero = _carrying(game, "salve", "firepot", "wand")
    hero["tracks"]["hp"]["value"] = 2
    ids = {c["name"]: c["id"] for c in hero["pack"]}
    state = _fight(game, hero)
    while game.current_actor(state) != "a:hero":
        state, _ = game.resolve_action(state, Action(kind="hold", actor_id="a:foe"), Rng(1))
    offered = {a.kind: a.targets for a in game.legal_actions(state, "a:hero")}
    assert offered[f"use:{ids['healing salve']}"] == []
    assert offered[f"use:{ids['a firepot']}"] == ["a:foe"]  # aimed: it names who
    assert f"use:{ids['a wand of mending']}" in offered

    salve = Action(kind=f"use:{ids['healing salve']}", actor_id="a:hero")
    state, effects = game.resolve_action(state, salve, Rng(1))
    assert effects[0].kind == "used" and effects[0].player_view == {"used": "healing salve"}
    mine = game.sheets(state)["a:hero"]
    assert mine["tracks"]["hp"]["value"] == 6 and "healing salve" not in {
        c["name"] for c in mine["pack"]
    }
    assert game.current_actor(state) == "a:hero"  # one act of two
    with pytest.raises(ValueError, match="nothing a:hero can use"):
        game.resolve_action(state, salve, Rng(1))
    before = game.sheets(state)["a:foe"]["tracks"]["hp"]["value"]
    with pytest.raises(ValueError, match="needs a target"):
        game.resolve_action(
            state, Action(kind=f"use:{ids['a firepot']}", actor_id="a:hero"), Rng(1)
        )
    state, _ = game.resolve_action(
        state, Action(kind=f"use:{ids['a firepot']}", actor_id="a:hero", target_id="a:foe"), Rng(1)
    )
    foe = game.sheets(state)["a:foe"]
    assert foe["tracks"]["hp"]["value"] < before and "marked" in foe["tags"]
    assert game.current_actor(state) == "a:foe"  # both acts taken
    # outside a fight an aimed thing has nobody to be used on
    with pytest.raises(CharSpecError):
        _manage(game, hero, do="use", thing=ids["a firepot"])
    # a fight's end gives back the charges a fight renews
    spent = _manage(game, hero, do="use", thing=ids["a wand of mending"], count=2)
    after = game.leave_encounter(_fight(game, spent), "a:hero")
    assert _thing(after, "a wand of mending")["charges"]["value"] == 2


async def test_a_player_uses_a_thing_as_their_move_through_the_engine(
    store: PostgresEventStore,
) -> None:
    config = deepcopy(_THINGS)
    config["definition"]["lists"]["kits"][0]["wares"] = ["salve"]
    c = await _campaign(store, config, spec=_HERO, encounters="turns")
    game = await registry.resolve_for_campaign(store, c)
    engine = Engine(store, ProviderRouter(bindings={}, default=_Narrator()), ruleset=game)
    await store.append_beat(
        c.branch_id, [actor_created(actor_id="a:brute", name="Brute", threat="weak")]
    )
    attack = BeatPlan(
        triggers=["violence"], mechanics=[PlanMechanic(affordance="strike.str", target="a:brute")]
    )
    wait = (await engine.run_beat(c, "p1", "I attack the brute", plan=attack)).encounter
    for _ in range(60):  # hold until a turn of theirs begins with the salve still to use
        if wait is None:
            break
        use = next((a for a in wait.legal_actions if a.kind.startswith("use:")), None)
        if use is not None:
            break
        wait = (await engine.run_beat(c, "p1", "hold", action=TurnChoice(kind="hold"))).encounter
    assert wait is not None and use is not None and use.targets == []
    after = (await engine.run_beat(c, "p1", "I use it", action=TurnChoice(kind=use.kind))).encounter
    if after is not None and after.participant_id == "p1":
        # the same turn goes on (two acts), and the salve is gone from what they may do
        assert all(not a.kind.startswith("use:") for a in after.legal_actions)
    for _ in range(60):
        if after is None:
            break
        spec = after.legal_actions[0]
        choice = TurnChoice(kind=spec.kind, target_id=spec.targets[0] if spec.targets else None)
        after = (await engine.run_beat(c, "p1", spec.kind, action=choice)).encounter
    mine = await own_character(store, c, "p1")
    assert mine.sheet is not None
    assert all(thing["ware"] != "salve" for thing in mine.sheet["pack"])  # used up, for good


def test_a_pack_that_weighs_past_its_limit_tags_its_carrier() -> None:
    game = _game(_THINGS)
    sheet = _sheet(game, _HERO)  # strength 3: a limit of 5
    bare = _strike_step(game, sheet)
    sheet = _manage(game, sheet, do="add", ware="salve", count=5)
    (choice,) = pending_choices(game, sheet)
    assert choice.options[-1] == {"load": True, "weight": 5, "limit": 5, "over": False}
    sheet = _manage(game, sheet, do="add", name="an anvil", weight=3)
    assert "burdened" in sheet["tags"] and _strike_step(game, sheet) == bare - 1
    sheet = _manage(game, sheet, do="drop", thing=_thing(sheet, "an anvil")["id"])
    assert "burdened" not in sheet["tags"] and _strike_step(game, sheet) == bare
    with pytest.raises(CharSpecError):
        _manage(game, sheet, do="add", name="x", weight=1001)


# --- what the phase-end review found (corrections to D-120..D-125) ---


def test_one_of_a_stack_readied_is_the_same_thing_in_every_way() -> None:
    game = _game(_THINGS)
    rune = [{"applies_to": ["strike"], "change": {"step": 2}}]
    sheet = _manage(
        game, _sheet(game, _HERO), do="add", name="a rune dagger", kind="weapon", count=3,
        weight=2, modifiers=rune, labels={"rarity": "rare"},
    )  # fmt: skip
    assert "burdened" in sheet["tags"]  # six against a limit of five
    stack = _thing(sheet, "a rune dagger")
    sheet = _manage(game, sheet, do="ready", thing=stack["id"], slot="hand")
    held = next(c for c in sheet["pack"] if c["name"] == "a rune dagger" and c["slot"])
    assert (held["count"], held["weight"], held["labels"]) == (1, 2, {"rarity": "rare"})
    assert held["modifiers"] == stack["modifiers"]
    assert "burdened" in sheet["tags"]  # nothing was put down
    full = _game(_with(_THINGS, pack={**_THINGS["definition"]["pack"], "room": 4, "load": None}))
    crowded = _manage(full, _sheet(full, _HERO), do="add", name="a dart", kind="weapon", count=2)
    with pytest.raises(CharSpecError):  # the one readied would be a fifth different thing
        _manage(full, crowded, do="ready", thing=_thing(crowded, "a dart")["id"], slot="hand")


def test_what_a_use_lends_is_held_to_craft_in_all_and_a_second_use_renews_it() -> None:
    game = _game(_THINGS)  # craft: two modifiers of up to five, two acts
    sheet = _sheet(game, _HERO)
    lend = {"lend": [{"applies_to": ["strike"], "change": {"step": 5}}], "acts": 1,
            "lasts": "encounter"}  # fmt: skip
    for too_much in ([lend, lend, lend], [{**lend, "acts": 2}, lend]):
        with pytest.raises(CharSpecError):
            _manage(game, sheet, do="add", name="a horn", use=too_much, charges={"max": 9})
    sheet = _manage(game, sheet, do="add", name="a horn", use=[lend, lend], charges={"max": 9})
    horn = _thing(sheet, "a horn")["id"]
    bare = _strike_step(game, _sheet(game, _HERO))
    sheet = _manage(game, sheet, do="use", thing=horn, count=5)
    assert len(sheet["lent"]) == 2 and _strike_step(game, sheet) == bare + 10
    # the game's own draught too: three drunk are one lent, not three
    oiled = _carrying(game, "oil", "oil", "oil")
    oiled = _manage(game, oiled, do="use", thing=_thing(oiled, "blade oil")["id"], count=3)
    assert len(oiled["lent"]) == 1
    # remaking a thing refills nothing
    sheet = _manage(game, sheet, do="craft", thing=horn, charges={"max": 9})
    assert _thing(sheet, "a horn")["charges"]["value"] == 4


def test_a_one_check_lend_waits_for_a_check_it_counts_in() -> None:
    pack = deepcopy(_THINGS["definition"]["pack"])
    pack["wares"].append(
        {"key": "rage", "name": "a red brew", "use": [{"lasts": "check", "lend": [
            {"applies_to": ["strike"], "when": {"has": ["marked"]}, "change": {"step": 2}}]}]}
    )  # fmt: skip
    game = _game(_with(_THINGS, pack=pack))
    sheet = _carrying(game, "rage")
    sheet = _manage(game, sheet, do="use", thing=_thing(sheet, "a red brew")["id"])
    calm = _check(game, sheet, "strike.str", 1)
    assert calm.sheet is None  # not marked: the brew didn't count, and isn't spent
    sheet["tags"].append("marked")
    assert _check(game, sheet, "strike.str", 1).sheet["lent"] == []


def test_the_packs_own_tag_is_its_alone_and_follows_a_rating_that_rises() -> None:
    base = _THINGS["definition"]["pack"]
    marked = {**base, "load": {"limit": 5, "over": "marked"}}  # the firepot gives `marked`
    lapsing = _with(_THINGS, tags=[{"key": "burdened", "lasts": 3}, {"key": "marked"}])
    for bad in (_with(_THINGS, pack=marked), lapsing):
        with pytest.raises(ValueError):
            _game(bad)
    game = _game(_THINGS)
    with pytest.raises(CharSpecError):  # nor may a thing a player makes give it
        _manage(game, _sheet(game, _HERO), do="add", name="x", use=[{"tag": "burdened"}])
    # growing stronger lifts the limit, and the tag goes with the answer that did it
    grown = _game(_with(_THINGS, advancement={"choice": "budget", "points": 1, "caps": {"max": 5}}))
    sheet = _manage(grown, _sheet(grown, _HERO), do="add", name="an anvil", weight=6)
    assert "burdened" in sheet["tags"]  # six against a limit of five
    sheet["tracks"]["xp"]["value"] = 3
    sheet["pending"] = ["advance"]
    sheet = answer_choice(grown, sheet, "advance", {"ratings": {"str": 1}})
    assert "burdened" not in sheet["tags"]  # strength four: a limit of six


def test_an_advancement_pick_gives_its_things_to_the_pack() -> None:
    config = _with(_THINGS, advancement={"choice": "pick", "from": "boons", "count": 1})
    config["definition"]["lists"]["boons"] = [
        {"key": "healer", "wares": ["salve"], "holdings": [{"name": "a bandage"}]}
    ]
    game = _game(config)
    sheet = _sheet(game, _HERO)
    sheet["tracks"]["xp"]["value"] = 3
    sheet["pending"] = ["advance"]
    sheet = answer_choice(game, sheet, "advance", {"picks": ["healer"]})
    assert {"healing salve", "a bandage"} <= {c["name"] for c in sheet["pack"]}


def test_a_slot_that_narrowed_holds_only_what_still_goes_there() -> None:
    game = _game(_THINGS)
    sheet = _sheet(game, _HERO)
    for name in ("a", "b"):
        sheet = _manage(game, sheet, do="add", name=name, kind="weapon")
        sheet = _manage(game, sheet, do="ready", thing=_thing(sheet, name)["id"], slot="hand")
    sheet = _manage(game, sheet, do="add", name="c", kind="charm")
    sheet = _manage(game, sheet, do="ready", thing=_thing(sheet, "c")["id"], slot="hand")
    pack = {**_THINGS["definition"]["pack"], "slots": [{"key": "hand", "fits": ["weapon"]}]}
    narrow = _game(_with(_THINGS, pack=pack))
    (choice,) = pending_choices(narrow, sheet)
    assert [o["name"] for o in choice.options if o.get("slot") == "hand"] == ["a"]


def test_a_game_with_cues_and_no_foes_still_tells_the_extractor_its_cues() -> None:
    from uro_core.pipeline.extraction import DEFAULT_ENV

    game = _game(_with(_CUED, foes=[]))
    assert game.threat_scale() is None
    told = DEFAULT_ENV.render("extractor.system.j2", cues=cues_of(game))
    assert "CUES" in told and "took: the character came to hold something" in told


# --- lent until ended, and a use that costs nothing (D-126) ---

_LIT = {"lend": [{"applies_to": ["strike"], "change": {"step": 2}}], "acts": 1,
        "lasts": "until_ended", "label": "Lit"}  # fmt: skip


def _switched(game: Any) -> tuple[dict[str, Any], str]:
    sheet = _manage(
        game, _sheet(game, _HERO), do="add", name="a brand", kind="weapon", use=[_LIT], kept=True
    )
    return sheet, _thing(sheet, "a brand")["id"]


def test_a_thing_may_be_switched_on_and_off_at_no_cost() -> None:
    game = _game(_THINGS)
    sheet, brand = _switched(game)
    bare = _strike_step(game, sheet)
    sheet = _manage(game, sheet, do="use", thing=brand)
    sheet = _manage(game, sheet, do="use", thing=brand)  # on again is still on, once
    kept = _thing(sheet, "a brand")
    assert (kept["count"], kept["charges"], len(sheet["lent"])) == (1, None, 1)
    assert _strike_step(game, sheet) == bare + 2
    (choice,) = pending_choices(game, sheet)
    shown = next(o for o in choice.options if o.get("thing") == brand)
    assert shown["kept"] is True and shown["lent"] == [sheet["lent"][0]["id"]]
    # it outlasts a check, a fight's end and a rest: only its holder ends it
    assert _check(game, sheet, "strike.str", 1).sheet is None
    assert game.leave_encounter(_fight(game, sheet), "a:hero")["lent"]
    rested = game.downtime(sheet, 30)
    assert (rested or sheet)["lent"]
    off = _manage(game, sheet, do="end", lent=sheet["lent"][0]["id"])
    assert off["lent"] == [] and _strike_step(game, off) == bare
    with pytest.raises(CharSpecError):
        _manage(game, off, do="end", lent="l9")
    # dropped while on, it takes back what it lent
    assert _manage(game, sheet, do="drop", thing=brand)["lent"] == []


def test_switching_and_ending_take_no_act_in_a_fight() -> None:
    game = _game(_THINGS)  # two acts a turn
    sheet, brand = _switched(game)
    state = _fight(game, sheet)
    while game.current_actor(state) != "a:hero":
        state, _ = game.resolve_action(state, Action(kind="hold", actor_id="a:foe"), Rng(1))
    on = Action(kind=f"use:{brand}", actor_id="a:hero")
    state, effects = game.resolve_action(state, on, Rng(1))
    assert effects[0].kind == "used" and game.current_actor(state) == "a:hero"
    lent = game.sheets(state)["a:hero"]["lent"][0]["id"]
    kinds = [a.kind for a in game.legal_actions(state, "a:hero")]
    assert f"end:{lent}" in kinds and f"use:{brand}" in kinds
    # lit, the turn has three acts (the game's two and the brand's one), all still to take
    strike = Action(kind="strike.str", actor_id="a:hero", target_id="a:foe")
    taken = 0
    while game.current_actor(state) == "a:hero" and game.is_over(state) is None and taken < 9:
        state, _ = game.resolve_action(state, strike, Rng(taken))
        taken += 1
    assert taken == 3 or game.is_over(state) is not None
    fresh = _fight(game, sheet)
    while game.current_actor(fresh) != "a:hero":
        fresh, _ = game.resolve_action(fresh, Action(kind="hold", actor_id="a:foe"), Rng(1))
    fresh, _ = game.resolve_action(fresh, on, Rng(1))
    off = Action(kind=f"end:{lent}", actor_id="a:hero")
    fresh, effects = game.resolve_action(fresh, off, Rng(1))
    assert effects[0].kind == "ended" and effects[0].player_view == {"ended": "a brand"}
    assert game.sheets(fresh)["a:hero"]["lent"] == [] and game.current_actor(fresh) == "a:hero"
    with pytest.raises(ValueError, match="nothing a:hero holds"):
        game.resolve_action(fresh, off, Rng(1))


def test_a_use_may_cost_nothing_and_settings_for_it_must_hold_together() -> None:
    game = _game(_THINGS)
    sheet = _sheet(game, _HERO)
    sheet["tracks"]["hp"]["value"] = 1
    sheet = _manage(
        game, sheet, do="add", name="a spring", use=[{"adjust": "hp", "by": 1}], kept=True
    )
    spring = _thing(sheet, "a spring")["id"]
    sheet = _manage(game, sheet, do="use", thing=spring, count=3)
    assert sheet["tracks"]["hp"]["value"] == 4 and _thing(sheet, "a spring")["count"] == 1
    refused = [
        {"do": "add", "name": "x", "kept": True},  # nothing to use
        {"do": "add", "name": "x", "kept": True, "use": [_LIT], "charges": {"max": 1}},
        {"do": "add", "name": "x", "kept": "yes", "use": [_LIT]},
        {"do": "craft", "thing": spring, "charges": {"max": 2}},  # kept and charges
        {"do": "end"},
    ]
    for bad in refused:
        with pytest.raises(CharSpecError):
            _manage(game, sheet, **bad)
    closed = _game(_WARES)  # a game whose craft allows no use
    with pytest.raises(CharSpecError):
        _manage(closed, _sheet(closed, _HERO), do="add", name="x", kept=True)
    lamp = {"key": "lamp", "name": "a lamp", "kept": True, "use": [_LIT]}
    assert _carrying(_game(_with(_THINGS, pack={"wares": [lamp]})), "lamp")["pack"][-1]["kept"]
    bare = {"key": "a", "name": "a", "kept": True}
    for bad in (bare, {**bare, "use": [_LIT], "charges": {"max": 1}}):
        with pytest.raises(ValueError):
            _game(_with(_THINGS, pack={"wares": [bad]}))


def test_settings_for_use_charges_acts_and_load_must_hold_together() -> None:
    bad_packs = [
        {"wares": [{"key": "a", "name": "a", "use": [{"lend": []}]}]},  # lends nothing
        {"wares": [{"key": "a", "name": "a", "use": [{"lend": [], "acts": 1, "lasts": "check"}]}]},
        {"wares": [{"key": "a", "name": "a", "use": [{"tag": "nope"}]}]},
        {"wares": [{"key": "a", "name": "a", "charges": {"max": 2}}]},  # charges, no use
        {"wares": [{"key": "a", "name": "a", "acts": 4}]},
        {"wares": [{"key": "a", "name": "a",
                    "use": [{"lend": [{"applies_to": ["nope"], "change": {"step": 1}}]}]}]},
        {"load": {"limit": 5, "over": "nope"}},
        {"load": {"limit": {"base": 1, "per": {"rating": "nope"}}, "over": "burdened"}},
        {"craft": {"acts": 4}},
    ]  # fmt: skip
    for bad in bad_packs:
        with pytest.raises(ValueError):
            _game(_with(CLASSIC, tags=[{"key": "burdened"}], pack=bad))
    with pytest.raises(ValueError):
        _game(_with(CLASSIC, encounter={"by": "dex", "acts": 0}))


# --- cues: what a game asks to be told of when the story shows it (D-122) ---

_CUED = _with(
    CLASSIC,
    cues=[
        {"key": "took", "describes": "the character came to hold something they did not have"},
        {"key": "lost", "describes": "the character no longer has something they had"},
    ],
)


class _Noticing(_Narrator):
    """An extractor that reports cues: two the game declared, a repeat, one it didn't, and a
    count that is no count."""

    asked: str = ""

    async def complete(self, req: CompletionRequest) -> str:
        if req.stage_tag != "extractor":
            return await super().complete(req)
        type(self).asked = "\n".join(m.content for m in req.messages)
        return json.dumps(
            {
                "actors": [],
                "claims": [],
                "cues": [
                    {"key": "took", "text": "the   brass key"},
                    {"key": "took", "text": "The Brass Key"},
                    {"key": "lost", "text": "three coins", "count": 3},
                    {"key": "took", "text": "a rope", "count": "many"},
                    {"key": "flew", "text": "away"},
                ],
            }
        )


def test_a_game_declares_its_cues_and_settings_refuse_a_cue_declared_twice() -> None:
    assert [(c.key, c.describes[:13]) for c in cues_of(_game(_CUED))] == [
        ("took", "the character"),
        ("lost", "the character"),
    ]
    assert cues_of(_game(CLASSIC)) == [] and cues_of(None) == []
    with pytest.raises(ValueError):
        _game(_with(CLASSIC, cues=[{"key": "took", "describes": "a"}] * 2))


async def test_a_beat_reports_the_cues_its_story_showed_and_changes_nothing_for_them(
    store: PostgresEventStore,
) -> None:
    c = await _campaign(store, _CUED, spec=_HERO)
    game = await registry.resolve_for_campaign(store, c)
    engine = Engine(store, ProviderRouter(bindings={}, default=_Noticing()), ruleset=game)
    before = (await own_character(store, c, "p1")).sheet
    beat = await engine.run_beat(c, "p1", "I pick up the brass key", plan=BeatPlan())
    # only the game's own keys, each thing once, a count only when it is one
    assert [(n.key, n.text, n.count) for n in beat.cues] == [
        ("took", "the brass key", None),
        ("lost", "three coins", 3),
        ("took", "a rope", None),
    ]
    # the extractor was told the game's cues in the game's own words
    assert "took: the character came to hold something" in _Noticing.asked
    assert '"cues"' in _Noticing.asked
    # a report and nothing more: the sheet is as it was, and the saved beat carries the cues
    assert (await own_character(store, c, "p1")).sheet == before
    (saved,) = [b for b in await store.recent_beats(c.branch_id, 5) if b.beat_id == beat.beat_id]
    assert [n.key for n in saved.cues] == ["took", "lost", "took"]


async def test_a_game_with_no_cues_is_asked_for_none_and_reports_none(
    store: PostgresEventStore,
) -> None:
    c = await _campaign(store, CLASSIC, spec=_HERO)
    game = await registry.resolve_for_campaign(store, c)
    engine = Engine(store, ProviderRouter(bindings={}, default=_Noticing()), ruleset=game)
    _Noticing.asked = ""
    beat = await engine.run_beat(c, "p1", "I pick up the brass key", plan=BeatPlan())
    assert beat.cues == [] and "CUES" not in _Noticing.asked and '"cues"' not in _Noticing.asked


# --- a foe the story showed, and suggestions written after the telling (D-127, D-128) ---


async def test_an_attack_on_someone_the_story_showed_makes_that_foe_and_opens_the_fight(
    store: PostgresEventStore,
) -> None:
    c = await _campaign(store, CLASSIC, spec=_HERO, encounters="turns")
    game = await registry.resolve_for_campaign(store, c)
    engine = Engine(store, ProviderRouter(bindings={}, default=_Narrator()), ruleset=game)
    # nobody named is on stage: the plan can only say who the story showed
    strike = PlanMechanic(affordance="strike.str", foe="  the hooded  cultist ", foe_threat="weak")
    attack = BeatPlan(triggers=["violence"], mechanics=[strike])
    beat = await engine.run_beat(c, "p1", "I swing at the hooded cultist", plan=attack)
    assert beat.mode == "encounter" and beat.encounter is not None
    foe = await store.find_actor_by_name(c.branch_id, "the hooded cultist")
    assert foe is not None and [(k.kind, k.name) for k in beat.created] == [
        ("actor", "the hooded cultist")
    ]
    sheet = await store.get_sheet(c.branch_id, foe.actor_id)
    assert sheet is not None and sheet["tracks"]["hp"]["max"] == 4  # the tier its threat picks
    assert any(foe.actor_id in a.targets for a in beat.encounter.legal_actions)
    # once that fight is over, the same words are someone else: a guard beaten yesterday is not
    # the guard at today's gate (and is no free win)
    for _ in range(60):
        wait = (await engine.run_beat(c, "p1", "hold", action=TurnChoice(kind="hold"))).encounter
        if wait is None:
            break
    else:
        await engine.abandon_encounter(c) if hasattr(engine, "abandon_encounter") else None
    if await store.open_encounters(c.branch_id) == []:
        again = await engine.run_beat(c, "p1", "I strike another hooded cultist", plan=attack)
        assert [k.name for k in again.created] == ["the hooded cultist"]
        assert again.created[0].id != foe.actor_id


async def test_a_made_foe_is_who_was_fought_and_nobody_else(store: PostgresEventStore) -> None:
    c = await _campaign(store, CLASSIC, spec=_HERO)  # fights resolve in one beat
    game = await registry.resolve_for_campaign(store, c)

    class _Guards(_Narrator):
        async def complete(self, req: CompletionRequest) -> str:
            if req.stage_tag != "extractor":
                return await super().complete(req)
            return json.dumps(
                {"actors": [{"name": "a guard", "role": "gate guard", "member_of": "House Veyr"}],
                 "factions": [{"name": "House Veyr", "description": "a noble house"}],
                 "claims": []}
            )  # fmt: skip

    engine = Engine(store, ProviderRouter(bindings={}, default=_Guards()), ruleset=game)
    attack = BeatPlan(
        triggers=["violence"],
        mechanics=[PlanMechanic(affordance="strike.str", foe="the guard", foe_threat="weak")],
    )
    beat = await engine.run_beat(c, "p1", "I cut the guard down", plan=attack)
    (made,) = beat.created
    # what the fight left behind names them by their words, never by a raw id
    claims = [k.statement for k in await store.list_claims(c.branch_id)]
    assert all(made.id not in text for text in claims)
    # a guard the story mentions later is not this one: nothing of theirs lands on the foe
    await engine.run_beat(c, "p1", "I walk on to the gate", plan=BeatPlan())
    assert await store.edges_from(c.branch_id, made.id) == []
    # words that name nobody make nobody
    for nothing in ("none", "n/a", "...", "the"):
        plan = BeatPlan(
            triggers=["violence"], mechanics=[PlanMechanic(affordance="strike.str", foe=nothing)]
        )
        assert (await engine.run_beat(c, "p1", "I swing", plan=plan)).created == []
    # someone the world already knows by those words is who is meant
    await store.append_beat(c.branch_id, [actor_created(actor_id="a:ferry", name="the ferryman")])
    known = BeatPlan(
        triggers=["violence"], mechanics=[PlanMechanic(affordance="strike.str", foe="a ferryman")]
    )
    assert (await engine.run_beat(c, "p1", "I hit the ferryman", plan=known)).created == []


def test_two_made_things_of_one_name_lend_apart_and_a_held_lend_needs_a_thing_that_stays() -> None:
    game = _game(_THINGS)
    sheet = _sheet(game, _HERO)
    for _ in range(2):
        sheet = _manage(game, sheet, do="add", name="a brand", kind="weapon", use=[_LIT], kept=True)
    first, second = (c["id"] for c in sheet["pack"] if c["name"] == "a brand")
    sheet = _manage(game, sheet, do="use", thing=first)
    sheet = _manage(game, sheet, do="use", thing=second)
    assert len(sheet["lent"]) == 2  # neither switched the other off
    (choice,) = pending_choices(game, sheet)
    lent = {o["thing"]: o["lent"] for o in choice.options if o.get("name") == "a brand"}
    assert all(len(ids) == 1 for ids in lent.values()) and lent[first] != lent[second]
    # stowed, a thing of its own keeps its id, so what it lent is still its own
    sheet = _manage(game, sheet, do="ready", thing=first, slot="hand")
    sheet = _manage(game, sheet, do="stow", thing=first)
    assert first in {c["id"] for c in sheet["pack"]}
    # dropping one takes back only what it lent
    assert len(_manage(game, sheet, do="drop", thing=first)["lent"]) == 1
    # a thing that is used up can't leave something on until ended
    with pytest.raises(CharSpecError):
        _manage(game, sheet, do="add", name="a flare", use=[_LIT])
    with pytest.raises(ValueError):
        _game(_with(_THINGS, pack={"wares": [{"key": "a", "name": "a", "use": [_LIT]}]}))


async def test_no_foe_is_made_where_play_may_not_make_people_or_the_plan_names_nobody(
    store: PostgresEventStore,
) -> None:
    from uro_core.domain.extraction_policy import ExtractionPolicy

    c = await _campaign(store, CLASSIC, spec=_HERO, encounters="turns")
    game = await registry.resolve_for_campaign(store, c)
    engine = Engine(store, ProviderRouter(bindings={}, default=_Narrator()), ruleset=game)
    nobody = BeatPlan(triggers=["violence"], mechanics=[PlanMechanic(affordance="strike.str")])
    assert (await engine.run_beat(c, "p1", "I swing at the air", plan=nobody)).encounter is None
    before = await store.get_extraction_policy()
    await store.set_extraction_policy(ExtractionPolicy(extract_actors=False))
    try:
        named = BeatPlan(
            triggers=["violence"],
            mechanics=[PlanMechanic(affordance="strike.str", foe="a watchman")],
        )
        beat = await engine.run_beat(c, "p1", "I attack the watchman", plan=named)
        assert beat.encounter is None and beat.created == []
    finally:
        await store.set_extraction_policy(before)


def test_the_planner_is_shown_what_was_just_told_and_how_to_name_a_foe() -> None:
    from uro_core.domain.events import BeatResolvedPayload
    from uro_core.pipeline.plan import build_planner_messages, parse_plan
    from uro_core.pipeline.recall import RecallBundle

    told = BeatResolvedPayload(
        beat_id="b", participant_id="p1", intent_text="I wait",
        narration="A hooded figure steps out of the fog and bars the way.",
    )  # fmt: skip
    recall = RecallBundle(recent_beats=[told], actors=[], claims=[], beliefs=[])
    game = _game(CLASSIC)
    asked = build_planner_messages(
        game.affordances(), recall, "a:hero", "I hit him", threat_words=("weak", "strong")
    )[1].content
    assert "THE STORY JUST NOW:\nA hooded figure steps out of the fog" in asked
    assert "`foe`" in asked and "one of: weak, strong" in asked
    # a model's null or list for a foe is nothing, not a lost plan
    plan = parse_plan(
        '{"mechanics": [{"affordance": "strike.str", "foe": null, "foe_threat": ["weak"]}]}'
    )
    assert plan is not None and (plan.mechanics[0].foe, plan.mechanics[0].foe_threat) == ("", "")


class _Suggesting(_Narrator):
    """An extractor that says what might be done next, with a repeat, a blank and a long one."""

    async def complete(self, req: CompletionRequest) -> str:
        if req.stage_tag != "extractor":
            return await super().complete(req)
        return json.dumps(
            {
                "actors": [],
                "claims": [],
                "suggestions": [
                    "Ask the ferryman his price", "ask the ferryman his  price", "", 7,
                    "x" * 200, "Wade across", "Turn back", "Wait for dusk", "Search the bank",
                ],
            }
        )  # fmt: skip


async def test_what_to_do_next_is_offered_after_the_telling_and_kept_with_the_turn(
    store: PostgresEventStore,
) -> None:
    c = await _campaign(store, CLASSIC, spec=_HERO)
    game = await registry.resolve_for_campaign(store, c)
    engine = Engine(store, ProviderRouter(bindings={}, default=_Suggesting()), ruleset=game)
    guessed = BeatPlan(suggestions=["Make camp and wait for the tide"])
    beat = await engine.run_beat(c, "p1", "I walk down to the river", plan=guessed)
    offered = ["Ask the ferryman his price", "Wade across", "Turn back", "Wait for dusk"]
    assert beat.suggestions == offered  # the reader of the narration, not the planner's guess
    (saved,) = [b for b in await store.recent_beats(c.branch_id, 5) if b.beat_id == beat.beat_id]
    assert saved.suggestions == offered
    # an extractor that offers none leaves the planner's
    quiet = Engine(store, ProviderRouter(bindings={}, default=_Narrator()), ruleset=game)
    assert (await quiet.run_beat(c, "p1", "I look around", plan=guessed)).suggestions == [
        "Make camp and wait for the tide"
    ]


# --- D-131, D-132: where a roll's step comes from, and a rating as it stands with what is worn ---


def test_a_roll_says_where_its_step_comes_from_when_more_than_the_rating_made_it() -> None:
    game = _game(_WARES)
    sheet = _sheet(game, _HERO)
    bare = _check(game, sheet, "strike.str", 1).player_view
    assert "parts" not in bare  # the rating alone: nothing to tell apart
    sheet = _manage(game, sheet, do="add", ware="fine_blade")
    blade = next(c for c in sheet["pack"] if c["ware"] == "fine_blade")
    sheet = _manage(game, sheet, do="ready", thing=blade["id"], slot="hand")
    ring = {"applies_to": ["strike"], "change": {"step": 1}}
    sheet = _manage(game, sheet, do="add", name="a salt-eaten ring", kind="charm", modifiers=[ring])
    sheet = _manage(game, sheet, do="ready", thing=sheet["pack"][-1]["id"], slot="hand")
    view = _check(game, sheet, "strike.str", 1).player_view
    rating, *rest = view["parts"]
    assert (rating["from"], rating["step"]) == ("rating", bare["step"])
    assert rating["reads"] == game.resolver.reads(bare["step"])  # a step said as the dice read it
    assert {"from": "worn", "name": "a salt-eaten ring", "step": 1} in rest
    assert {"from": "worn", "name": "a fine blade", "step": 1} in rest
    assert sum(part["step"] for part in view["parts"]) == view["step"]
    # a check none of it applies to says no parts
    assert "parts" not in _check(game, sheet, "persuade", 1).player_view
    # a tag on what the engine says they hold is the game's gear rule for that tag
    rule = {"tag": "weapon", "modifier": {"applies_to": ["strike"], "change": {"step": 1}}}
    game = _game(_with(CLASSIC, gear=[rule]))
    held = [Holding(item_id="i:1", name="a sword", data={"tags": ["weapon"]})]
    armed = _check(game, _sheet(game, _HERO), "strike.str", 1, holdings=held).player_view
    assert armed["parts"][1:] == [{"from": "gear", "tag": "weapon", "step": 1}]


def test_a_roll_names_what_a_used_thing_lent_it() -> None:
    game = _game(_THINGS)
    sheet = _carrying(game, "draught")
    sheet = _manage(game, sheet, do="use", thing=_thing(sheet, "a keen draught")["id"])
    view = _check(game, sheet, "strike.str", 1).player_view
    assert {"from": "lent", "name": "Keen", "step": 2} in view["parts"]


def test_a_rating_reads_as_it_stands_with_what_is_in_use() -> None:
    game = _game(_WARES)
    sheet = _sheet(game, _HERO)
    kept = game.sheet_reads(sheet)["ratings"]["str"]
    assert "with" not in kept
    strong = {"applies_to": ["str"], "change": {"step": 1}}
    sheet = _manage(game, sheet, do="add", name="a giant's belt", kind="charm", modifiers=[strong])
    belt = sheet["pack"][-1]
    assert "with" not in game.sheet_reads(sheet)["ratings"]["str"]  # packed away
    sheet = _manage(game, sheet, do="ready", thing=belt["id"], slot="hand")
    reads = game.sheet_reads(sheet)["ratings"]
    assert reads["str"]["step"] == kept["step"] and reads["str"]["reads"] == kept["reads"]
    assert reads["str"]["with"] == {
        "step": kept["step"] + 1,
        "word": game.d.scale.word(kept["step"] + 1),
        "reads": game.resolver.reads(kept["step"] + 1),
        "parts": [{"from": "worn", "name": "a giant's belt", "step": 1}],
    }
    assert "with" not in reads["dex"]  # a rating nothing changes reads as kept
    # a modifier on one action is that action's, never a rating's
    ring = {"applies_to": ["strike"], "change": {"step": 1}}
    plain = _sheet(game, _HERO)
    plain = _manage(game, plain, do="add", name="a ring", kind="charm", modifiers=[ring])
    plain = _manage(game, plain, do="ready", thing=plain["pack"][-1]["id"], slot="hand")
    assert all("with" not in reading for reading in game.sheet_reads(plain)["ratings"].values())


# --- D-133: what to do next, after the beat that ends a fight ---


class _AfterAFight(_Narrator):
    """An extractor that offers what to do next and names someone new; it counts its calls."""

    def __init__(self) -> None:
        super().__init__()
        self.read = 0

    async def complete(self, req: CompletionRequest) -> str:
        if req.stage_tag != "extractor":
            return await super().complete(req)
        self.read += 1
        return json.dumps(
            {
                "actors": [{"name": "a watcher on the wall", "role": "lookout"}],
                "claims": [],
                "suggestions": ["Search the fallen cultist", "Slip away before the watch comes"],
            }
        )


async def test_the_beat_that_ends_a_fight_offers_what_to_do_next_and_keeps_nothing_else_it_read(
    store: PostgresEventStore,
) -> None:
    offered = ["Search the fallen cultist", "Slip away before the watch comes"]
    attack = BeatPlan(
        triggers=["violence"],
        mechanics=[PlanMechanic(affordance="strike.str", foe="a cultist", foe_threat="weak")],
    )
    # a fight resolved in one beat ends in it
    c = await _campaign(store, CLASSIC, spec=_HERO)
    game = await registry.resolve_for_campaign(store, c)
    reader = _AfterAFight()
    engine = Engine(store, ProviderRouter(bindings={}, default=reader), ruleset=game)
    beat = await engine.run_beat(c, "p1", "I cut the cultist down", plan=attack)
    assert beat.encounter is None and beat.suggestions == offered and reader.read == 1
    (saved,) = [b for b in await store.recent_beats(c.branch_id, 5) if b.beat_id == beat.beat_id]
    assert saved.suggestions == offered
    # a fight's state is the ruleset's events alone: who the reader named is not made
    assert [k.name for k in beat.created] == ["a cultist"]
    assert await store.find_actor_by_name(c.branch_id, "a watcher on the wall") is None

    # turn by turn, only the beat that ends it is read
    c = await _campaign(store, CLASSIC, spec=_HERO, encounters="turns")
    game = await registry.resolve_for_campaign(store, c)
    reader = _AfterAFight()
    engine = Engine(store, ProviderRouter(bindings={}, default=reader), ruleset=game)
    beat = await engine.run_beat(c, "p1", "I swing at the cultist", plan=attack)
    assert beat.encounter is not None and beat.suggestions == [] and reader.read == 0
    for _ in range(60):
        turn = beat.encounter.legal_actions[0]
        choice = TurnChoice(kind=turn.kind, target_id=turn.targets[0] if turn.targets else None)
        beat = await engine.run_beat(c, "p1", "I press on", action=choice)
        if beat.encounter is None:
            break
        assert beat.suggestions == [] and reader.read == 0
    assert beat.encounter is None and beat.suggestions == offered and reader.read == 1


def test_a_rating_whose_modifiers_cancel_or_meet_the_floor_reads_as_kept() -> None:
    up = {"applies_to": ["str"], "change": {"step": 1}}
    down = {"applies_to": ["int"], "change": {"step": -1}}
    game = _game(_with(CLASSIC, modifiers=[up, {**up, "change": {"step": -1}}, down]))
    reads = game.sheet_reads(_sheet(game, _HERO))["ratings"]
    assert "with" not in reads["str"]  # +1 and -1: nothing changed
    assert _HERO["ratings"]["int"] == 0 and "with" not in reads["int"]  # held at the floor


def test_in_a_round_where_all_commit_each_roll_is_its_own_fighters_to_see() -> None:
    game = _game(_with(CLASSIC, encounter={"by": "simultaneous"}))
    start = game.start_encounter(EncounterCtx(encounter_id="e", combatants=_fighters(game)), Rng(0))
    first = game.current_actor(start)
    other = "a:foe" if first == "a:hero" else "a:hero"
    state, effects = game.resolve_action(
        start, Action(kind="strike.str", actor_id=first, target_id=other), Rng(1)
    )
    assert effects == []
    _, effects = game.resolve_action(
        state, Action(kind="strike.str", actor_id=other, target_id=first), Rng(1)
    )
    rolls = [e for e in effects if e.player_view]
    assert {e.actor_id for e in rolls} == {"a:hero", "a:foe"}
    # the runner shows a turn the first view that is nobody's or its actor's: never another's
    assert all(e.viewer == e.actor_id for e in rolls)


async def test_a_fight_that_waits_says_how_many_acts_the_turn_has(
    store: PostgresEventStore,
) -> None:
    c = await _campaign(store, _THINGS, spec=_HERO, encounters="turns")  # the game's two acts
    game = await registry.resolve_for_campaign(store, c)
    engine = Engine(store, ProviderRouter(bindings={}, default=_Narrator()), ruleset=game)
    await store.append_beat(
        c.branch_id, [actor_created(actor_id="a:brute", name="Brute", threat="strong")]
    )
    attack = BeatPlan(
        triggers=["violence"], mechanics=[PlanMechanic(affordance="strike.str", target="a:brute")]
    )
    wait = (await engine.run_beat(c, "p1", "I attack the brute", plan=attack)).encounter
    assert wait is not None and wait.acts is not None and wait.acts["of"] == 2
    status = await engine.fight_status(c)
    assert status is not None and status.acts == wait.acts  # on load too
    seen = {wait.acts["left"]}
    for _ in range(8):  # hold passes the turn: each new turn of theirs begins with both acts
        if wait is None:
            break
        if wait.acts["left"] == 2:
            strike = next(a for a in wait.legal_actions if a.kind == "strike.str")
            choice = TurnChoice(kind=strike.kind, target_id=strike.targets[0])
            after = (await engine.run_beat(c, "p1", "strike", action=choice)).encounter
            if after is not None:
                assert after.acts == {"left": 1, "of": 2}  # one taken, the turn goes on
                seen.add(1)
            break
        wait = (await engine.run_beat(c, "p1", "hold", action=TurnChoice(kind="hold"))).encounter
    assert 2 in seen


# --- D-136: a fight's own view, for a game where it matters who stands where ---


def _field_game() -> Any:
    """Classic six on a line of five squares: a strike needs its target one square away, and
    `move` takes a square. The places live in the ruleset's own fight state."""
    base = _game(CLASSIC)

    class _Field(type(base)):  # type: ignore[misc]
        def start_encounter(self, ctx: EncounterCtx, rng: Rng) -> Any:
            st = super().start_encounter(ctx, rng)
            st.places = {c.actor_id: 0 if c.is_pc else 3 for c in ctx.combatants}
            return st

        def legal_actions(self, state: Any, actor_id: str) -> list[Any]:
            at = state.places
            near = [a for a in at if a != actor_id and abs(at[a] - at[actor_id]) <= 1]
            specs = []
            for spec in super().legal_actions(state, actor_id):
                if spec.targets:
                    spec.targets = [t for t in spec.targets if t in near]
                    if not spec.targets:
                        continue
                specs.append(spec)
            free = [str(n) for n in range(5) if n not in at.values()]
            return [*specs, ActionSpec(kind="move", targets=free)]

        def resolve_action(self, state: Any, action: Action, rng: Rng) -> Any:
            if action.kind != "move":
                return super().resolve_action(state, action, rng)
            held = action.model_copy(update={"kind": "hold", "target_id": None})
            st, _ = super().resolve_action(state, held, rng)
            st.places = {**state.places, action.actor_id: int(action.target_id or 0)}
            moved = Effect(
                kind="moved",
                actor_id=action.actor_id,
                trace=f"{action.actor_id} moves to square {action.target_id}",
            )
            return st, [moved]

        def npc_action(self, state: Any, actor_id: str, rng: Rng) -> Action:
            return Action(kind="hold", actor_id=actor_id)

        def fight_view(self, state: Any) -> dict[str, Any]:
            return {"squares": 5, "at": dict(state.places)}

    game = base
    game.__class__ = _Field
    return game


def test_a_fights_view_is_a_small_json_object_or_nothing() -> None:
    state = _fight(_game(CLASSIC), _sheet(_game(CLASSIC), _HERO))
    assert fight_view(_game(CLASSIC), state) is None  # a ruleset that has none

    class _Says:
        def __init__(self, view: Any) -> None:
            self._view = view

        def fight_view(self, state: Any) -> Any:
            if isinstance(self._view, Exception):
                raise self._view
            return self._view

    assert fight_view(_Says({"at": {"a:hero": (1, 2)}}), state) == {"at": {"a:hero": [1, 2]}}
    for bad in (None, {}, [1], "a map", {"x": object()}, {"x": float("nan")}, {"x": "y" * 40_000},
                KeyError("gone"), AttributeError("no such square")):  # fmt: skip
        assert fight_view(_Says(bad), state) is None


async def test_a_game_that_keeps_places_shows_them_and_rules_by_them_through_the_engine(
    store: PostgresEventStore,
) -> None:
    c = await _campaign(store, CLASSIC, spec=_HERO, encounters="turns")
    engine = Engine(store, ProviderRouter(bindings={}, default=_Narrator()), ruleset=_field_game())
    await store.append_beat(
        c.branch_id, [actor_created(actor_id="a:brute", name="Brute", threat="strong")]
    )
    attack = BeatPlan(
        triggers=["violence"], mechanics=[PlanMechanic(affordance="strike.str", target="a:brute")]
    )
    wait = (await engine.run_beat(c, "p1", "I go for the brute", plan=attack)).encounter
    assert wait is not None and wait.view is not None
    hero = wait.actor_id
    assert wait.view == {"squares": 5, "at": {hero: 0, "a:brute": 3}}
    assert all(not a.kind.startswith("strike") for a in wait.legal_actions)  # out of reach
    status = await engine.fight_status(c)
    assert status is not None and status.view == wait.view  # on load too
    # a square is a target like any other: moving there is a turn, and it survives the replay
    move = TurnChoice(kind="move", target_id="2")
    beat = await engine.run_beat(c, "p1", "I close in", action=move)
    wait = beat.encounter
    assert wait is not None and wait.view == {"squares": 5, "at": {hero: 2, "a:brute": 3}}
    assert any(a.kind == "strike.str" and a.targets == ["a:brute"] for a in wait.legal_actions)


# --- kinds of foe (D-163) ---

_OGRES = [
    {"key": "weak_one", "steps": 0, "threat": ["weak"]},
    {"key": "ogre", "kind": "ogre", "steps": 2, "tracks": {"hp": 20}},
    {"key": "thin_ogre", "kind": "ogre", "threat": ["weak"], "steps": 1, "looks": "skin and bone"},
    {
        "key": "purple_ogre", "kind": "ogre", "threat": ["deadly"], "steps": 1,
        "against": "facing", "ratings": {"dex": 2}, "tags": ["raging"],
        "looks": "purple, and quick",
    },
]  # fmt: skip


def _ogres() -> Any:
    tags = [*CLASSIC["definition"].get("tags", []), {"key": "raging", "label": "Raging"}]
    return _game(_with(CLASSIC, foes=_OGRES, tags=tags))


def test_a_kind_of_foe_has_weak_and_deadly_ones_of_its_own() -> None:
    game = _ogres()
    scale = game.threat_scale()
    assert scale.kinds == ("ogre",) and "deadly" in scale.words
    plain, weak = _sheet(game, threat="ogre"), _sheet(game, threat="weak ogre")
    assert set(plain["ratings"].values()) == {2} and set(weak["ratings"].values()) == {1}
    assert looks_of(game, weak) == "skin and bone" and looks_of(game, plain) == ""
    # a word this kind has nothing for is the plain one, and no kind is the word's own tier
    assert _sheet(game, threat="strong ogre") == plain
    assert set(_sheet(game, threat="weak")["ratings"].values()) == {0}


def test_a_tier_may_keep_up_with_those_it_faces() -> None:
    game = _ogres()
    top = game.d.scale.max

    def deadly(*best: int) -> dict[str, Any]:
        facing = [_sheet(game) for _ in best]
        for sheet, step in zip(facing, best, strict=True):
            sheet["ratings"] = dict.fromkeys(sheet["ratings"], step)
        spec = CharSpec(threat="deadly ogre", facing=facing)
        return build_character(game, spec, Rng(0))

    low, high = deadly(1), deadly(3)
    assert (low["ratings"]["str"], high["ratings"]["str"]) == (2, 4)
    assert high["ratings"]["dex"] == min(top, 6) and "raging" in high["tags"]
    assert deadly(1, 3)["ratings"]["str"] == 3
    assert max(deadly(top)["ratings"].values()) == top


@pytest.mark.parametrize(
    ("foe", "says"),
    [
        ({"kind": "ogre", "ratings": {"nope": 1}}, "nope"),
        ({"kind": "ogre", "tags": ["nope"]}, "nope"),
        ({"kind": "weak"}, "both a threat word and a kind"),
        ({"kind": "average"}, "both a threat word and a kind"),  # one of the five no tier lists
        ({"kind": "troll", "looks": "x" * 301}, "at most 300"),
        ({"threat": ["weak"]}, "already picks a tier"),
        ({"kind": "ogre"}, "already picks a tier"),
    ],
)
def test_a_kind_that_does_not_fit_the_game_is_refused(foe: dict[str, Any], says: str) -> None:
    tags = [*CLASSIC["definition"].get("tags", []), {"key": "raging", "label": "Raging"}]
    with pytest.raises(Exception, match=says):
        _game(_with(CLASSIC, foes=[*_OGRES, {"key": "x", "steps": 0, **foe}], tags=tags))


def test_a_foe_cannot_wear_what_something_else_takes_off() -> None:
    def refused(config: dict[str, Any], tag: str, says: str) -> None:
        foe = {"key": "x", "steps": 0, "kind": "troll", "tags": [tag]}
        _game(_with(config, foes=[{**foe, "tags": []}]))
        with pytest.raises(ValueError, match=says):
            _game(_with(config, foes=[foe]))

    refused(_THINGS, "burdened", "is also given or taken elsewhere")
    tracks = deepcopy(CLASSIC["definition"]["tracks"])
    next(x for x in tracks if x["key"] == "hp")["at_min"] = "spent"
    tags = [*CLASSIC["definition"].get("tags", []), {"key": "spent"}]
    refused(_with(CLASSIC, tracks=tracks, tags=tags), "spent", "a track's to give and take")


def test_a_game_without_ratings_still_builds_a_foe_that_keeps_up() -> None:
    foe = {"key": "o", "threat": ["weak"], "steps": 0, "against": "facing"}
    game = _game({"definition": {"foes": [foe]}})
    assert _sheet(game, threat="weak")["ratings"] == {}


def test_all_of_a_foes_looks_are_told() -> None:
    said = "x" * 300
    game = _game(_with(CLASSIC, foes=[{"key": "o", "kind": "ogre", "steps": 0, "looks": said}]))
    assert looks_of(game, _sheet(game, threat="ogre")) == said
