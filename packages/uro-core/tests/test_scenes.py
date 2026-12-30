"""Whose scene a turn begins in, and what a saved scene may say (D-145), as the review of #229 left
them. These read the prompts and the saved beats; no model."""

import json
from collections.abc import AsyncIterator
from typing import Any

from uro_core.adapters.postgres.store import PostgresEventStore
from uro_core.characters import start_campaign
from uro_core.domain.events import (
    DomainEvent,
    SceneTold,
    actor_created,
    beat_resolved,
    place_created,
)
from uro_core.domain.ids import new_id
from uro_core.errors import ProviderError
from uro_core.pipeline.encounter import TurnChoice
from uro_core.pipeline.engine import BeatResult, Engine
from uro_core.pipeline.plan import BeatPlan, PlanMechanic
from uro_core.pipeline.recall import assemble_recall
from uro_core.providers.adapters.stub import StubProvider
from uro_core.providers.base import CompletionRequest
from uro_core.providers.router import ProviderRouter
from uro_core.rulesets.uro_basic import UroBasic
from uro_core.timeline.models import Campaign


class _Teller(StubProvider):
    """Tells `words`, finds `found` in them, and keeps what each role was shown."""

    def __init__(self, words: str = "The tide turns.", **found: Any) -> None:
        super().__init__()
        self.words, self.found = words, found
        self.shown: dict[str, str] = {}

    async def stream(self, request: CompletionRequest) -> AsyncIterator[str]:
        self.shown[request.stage_tag] = "\n\n".join(m.content for m in request.messages)
        yield self.words

    async def complete(self, request: CompletionRequest) -> str:
        self.shown[request.stage_tag] = "\n\n".join(m.content for m in request.messages)
        if request.stage_tag == "extractor":
            return json.dumps(self.found)
        return '{"intent_class": "action", "triggers": [], "mechanics": []}'


def _line(told: str, start: str) -> str:
    return next((x for x in told.splitlines() if x.startswith(start)), "")


async def _story(
    store: PostgresEventStore, teller: StubProvider, *extra: DomainEvent
) -> tuple[Engine, Campaign, str]:
    w = await store.create_world(f"scene {new_id()}")
    c = await start_campaign(
        store, w.world_id, w.main_branch_id, participant_id="p1", new_pc_name="Ada",
        spec={"level": 3, "abilities": {"STR": 16}}, seed=11, encounters="turns",
    )  # fmt: skip
    await store.append_beat(
        c.branch_id, [actor_created(actor_id="a:mera", name="Mera", role="innkeeper"), *extra]
    )
    pc = await store.pc_for_participant(c.campaign_id, "p1")
    assert pc is not None
    engine = Engine(store, ProviderRouter(bindings={}, default=teller), ruleset=UroBasic())
    return engine, c, pc


async def _told(store: PostgresEventStore, branch: str, **kw: Any) -> None:
    await store.append_beat(
        branch,
        [
            beat_resolved(
                **{
                    "beat_id": new_id(),
                    "participant_id": "p1",
                    "intent_text": "I wait.",
                    "narration": "Rain.",
                    **kw,
                }
            )
        ],
    )


def _attack(target: str = "", foe: str = "") -> BeatPlan:
    return BeatPlan(
        triggers=["violence"], mechanics=[PlanMechanic(affordance="attack", target=target, foe=foe)]
    )


async def _to_the_end(engine: Engine, c: Campaign, beat: BeatResult) -> None:
    for _ in range(60):
        if beat.encounter is None:
            return
        spec = beat.encounter.legal_actions[0]
        choice = TurnChoice(kind=spec.kind, target_id=spec.targets[0] if spec.targets else None)
        beat = await engine.run_beat(c, "p1", spec.kind, action=choice)
    raise AssertionError("the fight never ended")


async def test_a_fight_never_says_the_one_fought_isnt_there(store: PostgresEventStore) -> None:
    teller = _Teller()
    engine, c, pc = await _story(store, teller)
    await _told(store, c.branch_id, pc_actor_id=pc, scene=SceneTold(place="the quay"))
    opened = await engine.run_beat(c, "p1", "I go for Mera.", plan=_attack("a:mera"))
    assert (
        "NOT here" not in teller.shown["narrator"] and "nobody else" not in teller.shown["narrator"]
    )
    assert opened.encounter is not None
    spec = next(a for a in opened.encounter.legal_actions if a.targets)
    await engine.run_beat(
        c, "p1", "Again.", action=TurnChoice(kind=spec.kind, target_id=spec.targets[0])
    )
    told = teller.shown["narrator"]
    assert "NOT here" not in told and "nobody else" not in told and "Mera" in told


async def test_each_player_begins_in_their_own_scene(store: PostgresEventStore) -> None:
    _, c, ada = await _story(store, _Teller())
    bo = await store.bind_pc(c.campaign_id, "p2", new_pc_name="Bo")
    cy = await store.bind_pc(c.campaign_id, "p3", new_pc_name="Cy")
    scene = SceneTold(place="the inn", present=["a:mera", bo])
    await _told(store, c.branch_id, pc_actor_id=ada, scene=scene)

    async def begins(pc: str) -> SceneTold | None:
        return (await assemble_recall(store, c.branch_id, "x", 8, pc_actor_id=pc)).scene

    assert await begins(ada) == scene
    his = await begins(bo)  # she is beside him, and he isn't beside himself
    assert his is not None and (his.place, his.present) == ("the inn", ["a:mera", ada])
    assert await begins(cy) is None  # nobody said where Cy is
    await _told(store, c.branch_id, pc_actor_id=cy, scene=SceneTold(place="the mill"))
    assert await begins(ada) == scene


async def test_someone_new_isnt_told_anothers_story_as_theirs(store: PostgresEventStore) -> None:
    teller = _Teller()
    engine, c, ada = await _story(store, teller)
    await _told(
        store, c.branch_id, pc_actor_id=ada, synopsis="You murdered the miller.",
        scene=SceneTold(place="the mill", present=["a:mera"]),
    )  # fmt: skip
    for _ in range(8):  # past the window whose prose is shown
        await _told(store, c.branch_id, pc_actor_id=ada, scene=SceneTold(place="the mill"))
    await engine.run_beat(c, "p1", "I walk.")
    assert "- You murdered the miller." in teller.shown["narrator"]  # her own
    head = (await store.get_branch(c.branch_id)).head_commit  # type: ignore[union-attr]
    fork = await store.fork_branch(c.world_id, head, "else")  # type: ignore[arg-type]
    new = await start_campaign(
        store, c.world_id, fork.branch_id, participant_id="p9", new_pc_name="Nils", spec={}
    )
    await engine.run_beat(new, "p9", "I arrive.")
    told = teller.shown["narrator"]
    assert '- (Ada\'s turn: "you" is Ada) You murdered the miller.' in told
    assert "THE SCENE AS THIS TURN BEGINS" not in told


async def test_a_scene_never_names_a_place_the_story_hasnt(store: PostgresEventStore) -> None:
    secret = "The Cellar of the Murdered King"
    teller = _Teller(
        "You go down into the cellar under the inn, and Halbrecht follows.",
        scene={"place": "the cellar", "present": ["Halbrecht"]},
    )
    engine, c, _ = await _story(
        store,
        teller,
        place_created(place_id="p:secret", name=secret),
        place_created(place_id="p:lantern", name="The Gilded Lantern"),
        actor_created(actor_id="a:duke", name="Osric Halbrecht the Usurper"),
    )

    async def scene() -> SceneTold | None:
        await engine.run_beat(c, "p1", "I go on.")
        return (await store.recent_beats(c.branch_id, 1))[0].scene

    assert await scene() == SceneTold(place="the cellar", others=["Halbrecht"])
    teller.found["scene"] = {"place": "Cellar", "present": []}  # a capital changes nothing
    assert await scene() == SceneTold(place="Cellar")
    # one the story has named is found by part of its name, and still kept as told
    teller.words = "You are back at The Gilded Lantern."
    teller.found["scene"] = {"place": "the Lantern", "present": []}
    assert await scene() == SceneTold(place_id="p:lantern", place="the Lantern")


async def test_the_beat_that_ends_a_fight_names_only_who_exists(store: PostgresEventStore) -> None:
    teller = _Teller(
        "Old Maren pulls you off the guard.",
        actors=[{"name": "Old Maren"}],
        scene={"place": "", "present": ["Old Maren", "the guard"]},
    )
    engine, c, _ = await _story(store, teller)
    await _to_the_end(
        engine, c, await engine.run_beat(c, "p1", "I swing.", plan=_attack(foe="the guard"))
    )
    known = {a.actor_id: a.name for a in await store.list_actors(c.branch_id)}
    ended = (await store.recent_beats(c.branch_id, 1))[0].scene
    assert ended is not None
    assert [known[i] for i in ended.present] == ["the guard"]  # this fight's own
    assert ended.others == ["Old Maren"]

    # a guard met later is nobody's foe: known by the words alone, and on one line only
    teller.words = "A guard nods as you pass."
    teller.found = {"scene": {"place": "", "present": ["the guard"]}}
    await engine.run_beat(c, "p1", "I walk to the gate.")
    later = (await store.recent_beats(c.branch_id, 1))[0].scene
    assert later == SceneTold(others=["the guard"])
    await engine.run_beat(c, "p1", "I greet the guard.")
    assert _line(teller.shown["narrator"], "- Here with").endswith(": the guard")
    assert "NOT here" not in teller.shown["narrator"] + teller.shown["planner"]


async def test_a_skip_ends_the_scene(store: PostgresEventStore) -> None:
    teller = _Teller()
    engine, c, pc = await _story(store, teller)
    scene = SceneTold(place="the inn", present=["a:mera"])
    await _told(store, c.branch_id, pc_actor_id=pc, scene=scene)
    await engine.agenda_tick(c.branch_id, 3)
    await engine.run_beat(c, "p1", "I look for Mera.")
    told = teller.shown["narrator"]
    assert "That scene is over" in told and "THE SCENE AS THIS TURN BEGINS" not in told
    assert "NOT here" not in teller.shown["planner"]


async def test_the_scene_that_stands_keeps_its_people(store: PostgresEventStore) -> None:
    teller = _Teller()
    engine, c, pc = await _story(store, teller)
    await _told(store, c.branch_id, pc_actor_id=pc, scene=SceneTold(present=["a:mera"]))
    await _told(store, c.branch_id, pc_actor_id=pc)  # nothing was said of this one
    await engine.run_beat(c, "p1", "I thank her.")
    assert "Mera" in _line(teller.shown["narrator"], "- Here with the player's character")


class _Lossy(_Teller):
    """Loses the extractor or the embedder, and never in a way worth trying again."""

    lose = ""
    unsupported = False

    async def complete(self, request: CompletionRequest) -> str:
        if request.stage_tag == "extractor" and self.lose == "extractor":
            raise ProviderError("timed out")
        return await super().complete(request)

    async def embed(self, texts: list[str]) -> list[list[float]]:
        if self.lose == "embedder":
            raise ProviderError("timed out", unsupported=self.unsupported)
        return await super().embed(texts)


async def test_what_a_turn_lost_is_said_for_a_timeout_and_a_fights_end(
    store: PostgresEventStore,
) -> None:
    teller = _Lossy()
    engine, c, _ = await _story(store, teller)
    teller.lose = "embedder"
    assert (await engine.run_beat(c, "p1", "I wait.")).degraded == ["recall"]
    teller.unsupported = True  # a chat model bound to embed: a setting, said at start
    assert (await engine.run_beat(c, "p1", "I wait.")).degraded == []
    teller.lose = "extractor"
    await _to_the_end(
        engine, c, await engine.run_beat(c, "p1", "I go for Mera.", plan=_attack("a:mera"))
    )
    assert (await store.recent_beats(c.branch_id, 1))[0].degraded == ["extraction"]
