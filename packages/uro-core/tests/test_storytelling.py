"""What the narrator and the planner are told of the player's character, the scene and the story
(D-144 to D-147). These read the prompts, not prose: whether a model uses them well is a live
question."""

import asyncio
import json
from collections.abc import AsyncIterator
from typing import Any

import pytest
from uro_core.adapters.postgres.store import PostgresEventStore
from uro_core.domain.events import SceneTold, actor_created, beat_resolved, item_created
from uro_core.domain.ids import new_id
from uro_core.pipeline.engine import Engine
from uro_core.pipeline.extraction import parse_extraction
from uro_core.pipeline.plan import build_planner_messages
from uro_core.pipeline.recall import RecallBundle, assemble_recall
from uro_core.providers.adapters.stub import StubProvider
from uro_core.providers.base import CompletionRequest
from uro_core.providers.router import ProviderRouter
from uro_core.rulesets.base import CharSpec, best_and_worst, sheet_lines
from uro_core.rulesets.registry import resolve
from uro_core.rulesets.rng import Rng
from uro_core.timeline.models import Campaign


class _Teller(StubProvider):
    """Answers each role as told, and keeps what each was shown."""

    def __init__(self, **found: Any) -> None:
        super().__init__()
        self.found = found
        self.shown: dict[str, str] = {}

    def _keep(self, request: CompletionRequest) -> None:
        self.shown[request.stage_tag] = "\n\n".join(m.content for m in request.messages)

    async def stream(self, request: CompletionRequest) -> AsyncIterator[str]:
        self._keep(request)
        yield "Mera wipes the bar."

    async def complete(self, request: CompletionRequest) -> str:
        self._keep(request)
        if request.stage_tag == "extractor":
            return json.dumps(self.found)
        return '{"intent_class": "action", "triggers": [], "mechanics": []}'


async def _table(
    store: PostgresEventStore, teller: StubProvider, ruleset: str = "uro-basic"
) -> tuple[Engine, Campaign]:
    rules = resolve(ruleset)
    w = await store.create_world(f"told {new_id()}")
    c = await store.start_campaign(
        w.world_id,
        w.main_branch_id,
        participant_id="p1",
        new_pc_name="Ada Venn",
        new_pc_id="a:ada",
        pc_sheet=rules.new_character(CharSpec(), Rng(0)),
        ruleset_id=rules.id,
    )
    await store.append_beat(
        c.branch_id,
        [
            actor_created(actor_id="a:mera", name="Mera", role="innkeeper"),
            actor_created(actor_id="a:duke", name="Duke Halbrecht", role="ruler"),
            item_created(item_id="i:k", name="a brass key", owner_ref="a:ada"),
        ],
    )
    return Engine(store, ProviderRouter(bindings={}, default=teller), ruleset=rules), c


async def test_the_narrator_knows_the_character_before_anyone_names_them(
    store: PostgresEventStore,
) -> None:
    teller = _Teller()
    engine, c = await _table(store, teller)
    await engine.run_beat(c, "p1", "I look around.")
    told = teller.shown["narrator"]
    assert 'THE PLAYER\'S CHARACTER ("you"): Ada Venn.' in told
    assert "Hit points: " in told and "Carries: a brass key" in told


@pytest.mark.parametrize("ruleset", ["uro-basic", "uro-pbta", "uro-pool"])
def test_every_built_in_says_how_a_character_stands(ruleset: str) -> None:
    rules = resolve(ruleset)
    lines = sheet_lines(rules, rules.new_character(CharSpec(), Rng(0)))
    assert lines and all(isinstance(line, str) and line for line in lines)
    assert sheet_lines(rules, {"nonsense": True}) == []  # never fails a turn
    assert sheet_lines(object(), {}) == [] and sheet_lines(rules, None) == []


def test_best_and_worst_says_nothing_of_someone_even() -> None:
    assert best_and_worst({"Might": 2, "Wits": 2}) == []
    assert best_and_worst({"Might": 3, "Wits": 1, "Grace": 3}) == [
        "Best at: Might, Grace",
        "Worst at: Wits",
    ]


async def test_someone_only_spoken_of_is_not_here(store: PostgresEventStore) -> None:
    # The reviewers' case: "I walk out to the docks alone and wonder whether Duke Halbrecht…" told
    # the narrator the Duke was PRESENT.
    teller = _Teller(
        synopsis="You asked Mera about the Duke.",
        scene={"place": "the Gilded Lantern", "present": ["Mera", "the ferryman", "you"]},
    )
    engine, c = await _table(store, teller)
    await engine.run_beat(c, "p1", "I ask Mera about Duke Halbrecht.")
    kept = (await store.recent_beats(c.branch_id, 1))[0]
    assert kept.scene == SceneTold(
        place="the Gilded Lantern", present=["a:mera"], others=["the ferryman"]
    )
    await engine.run_beat(c, "p1", "I wonder whether Duke Halbrecht knows.")
    told, planned = teller.shown["narrator"], teller.shown["planner"]
    assert "- Where: the Gilded Lantern" in told
    assert "- Here with the player's character: Mera (innkeeper), the ferryman" in told
    assert "NOT here" in told.split("Duke Halbrecht (ruler)")[0].splitlines()[-1]
    assert "Duke Halbrecht [a:duke] (ruler) — NOT here" in planned
    assert "Mera [a:mera] (innkeeper)\n" in planned


async def test_who_is_here_stays_here_while_nobody_names_them(store: PostgresEventStore) -> None:
    _, c = await _table(store, StubProvider())
    await store.append_beat(
        c.branch_id,
        [
            beat_resolved(
                beat_id="b",
                participant_id="p1",
                intent_text="I wait.",
                narration="She pours another.",
                scene=SceneTold(present=["a:mera"]),
            )
        ],
    )
    recall = await assemble_recall(store, c.branch_id, "I thank her.", 8)
    assert [a.name for a in recall.actors] == ["Mera"]


async def test_alone_is_alone_and_unsaid_is_unsaid(store: PostgresEventStore) -> None:
    teller = _Teller(scene={"place": "", "present": []})
    engine, c = await _table(store, teller)
    await engine.run_beat(c, "p1", "I leave Mera and walk out.")
    assert "NAMED LATELY" in teller.shown["narrator"]  # nobody had said yet
    await engine.run_beat(c, "p1", "I walk on.")
    assert "- Here with the player's character: nobody else" in teller.shown["narrator"]
    for odd in ('{"scene": null}', '{"scene": {"place": "x"}}', '{"scene": "here"}', "{}"):
        extraction = parse_extraction(odd)
        assert extraction is not None and extraction.scene is None


async def test_the_story_past_the_window_is_told_in_sentences(store: PostgresEventStore) -> None:
    teller = _Teller()
    engine, c = await _table(store, teller)
    for n in range(60):
        await store.append_beat(
            c.branch_id,
            [
                beat_resolved(
                    beat_id=f"b{n}",
                    participant_id="p1",
                    intent_text=f"I do {n}.",
                    narration=f"Prose {n}.",
                    synopsis="" if n == 7 else f"You did thing {n}.",
                )
            ],
        )
    await engine.run_beat(c, "p1", "I go on.")
    told = teller.shown["narrator"]
    story = [
        int(line.removeprefix("- You did thing ").rstrip("."))
        for line in told.splitlines()
        if line.startswith("- You did thing ")
    ]
    # how it opened, then the forty before the eight whose prose is still shown
    assert story == [0, 1, 2, *range(12, 52)]
    assert "Prose 52." in told and "Prose 51." not in told


async def test_a_fork_tells_its_own_past(store: PostgresEventStore) -> None:
    _, c = await _table(store, StubProvider())

    async def beat(branch: str, words: str) -> str:
        commit = await store.append_beat(
            branch,
            [
                beat_resolved(
                    beat_id=new_id(),
                    participant_id="p1",
                    intent_text="i",
                    narration="n",
                    synopsis=words,
                )
            ],
        )
        return commit.commit_id

    root = await beat(c.branch_id, "One.")
    await beat(c.branch_id, "Two.")
    fork = await store.fork_branch(c.world_id, root, "else")
    await beat(fork.branch_id, "Other.")
    told = await store.synopses(fork.branch_id, skip=0, first=3, last=40)
    assert [b.synopsis for b in told] == ["One.", "Other."]
    assert await store.synopses(fork.branch_id, skip=2, first=3, last=40) == []


def test_the_planner_is_shown_only_this_games_moves() -> None:
    # A game with no `persuade` was told to invoke it, by name
    empty = RecallBundle(recent_beats=[], actors=[], claims=[], beliefs=[])

    def system(ruleset: str) -> str:
        return build_planner_messages(resolve(ruleset).affordances(), empty, "a", "x")[0].content

    assert "invoke `persuade`" in system("uro-basic")
    names = {a.id for a in resolve("uro-pbta").affordances()}
    for word in ("persuade", "attack"):
        assert word in names or f"`{word}`" not in system("uro-pbta")


async def test_the_planner_doesnt_wait_for_older_memories(store: PostgresEventStore) -> None:
    order: list[str] = []

    class _Slow(_Teller):
        async def embed(self, texts: list[str]) -> list[list[float]]:
            order.append("search starts")
            await asyncio.sleep(0.05)
            order.append("search ends")
            return await super().embed(texts)

        async def complete(self, request: CompletionRequest) -> str:
            if request.stage_tag == "planner":
                order.append("planned")
            return await super().complete(request)

        async def stream(self, request: CompletionRequest) -> AsyncIterator[str]:
            order.append("told")
            async for chunk in super().stream(request):
                yield chunk

    engine, c = await _table(store, _Slow())
    await engine.run_beat(c, "p1", "I look around.")
    assert order.index("planned") < order.index("search ends") < order.index("told")
