"""Who may reach a campaign over the API (D-141), and what a client may send (D-140, D-142), on a
real store."""

import asyncio
import json
from collections.abc import AsyncIterator
from typing import Any

import httpx
import pytest
from starlette.testclient import TestClient
from starlette.websockets import WebSocketDisconnect
from uro_core.adapters.postgres.store import PostgresEventStore
from uro_core.domain.ids import new_id
from uro_core.pipeline.engine import Engine
from uro_core.pipeline.plan import BeatPlan, PlanMechanic
from uro_core.providers.adapters.stub import StubProvider
from uro_core.providers.router import ProviderRouter
from uro_core.rulesets.base import CharSpec
from uro_core.rulesets.rng import Rng
from uro_core.rulesets.uro_pbta import UroPbtA
from uro_core.timeline.models import Campaign
from uro_server.app import MAX_TEXT_CHARS, create_app, engine_deps

TOKENS = {"op": "gm", "ada": "ada", "bob": "bob"}  # ada and bob are plain `--token` players


class _Table:
    """A server over a store with one campaign of ada's, and what a caller gets from it."""

    def __init__(self, store: PostgresEventStore) -> None:
        self.store = store
        self.engine = Engine(store, ProviderRouter(bindings={}, default=StubProvider()))
        self.app = create_app(engine_deps(store, self.engine, TOKENS, admin_tokens={"op"}))
        self.http = httpx.AsyncClient(
            transport=httpx.ASGITransport(app=self.app), base_url="http://test"
        )

    async def campaign(self, player: str, name: str) -> Campaign:
        w = await self.store.create_world(f"{name} {new_id()}")
        return await self.store.start_campaign(
            w.world_id, w.main_branch_id, participant_id=player, new_pc_name=name
        )

    async def ask(self, method: str, path: str, token: str, **kw: Any) -> httpx.Response:
        return await self.http.request(
            method, path, headers={"authorization": f"Bearer {token}"}, **kw
        )


@pytest.fixture
async def table(store: PostgresEventStore) -> AsyncIterator[_Table]:
    t = _Table(store)
    yield t
    await t.http.aclose()


READS = ("state", "chronicle", "roster", "pacing", "consistency", "codex", "encounter")


async def test_a_players_reads_stop_at_campaigns_they_play_in(table: _Table) -> None:
    c = await table.campaign("ada", "Ada")
    for what in READS:
        path = f"/campaigns/{c.campaign_id}/{what}"
        assert (await table.ask("GET", path, "ada")).status_code == 200, what
        assert (await table.ask("GET", path, "op")).status_code == 200, what
        refused = await table.ask("GET", path, "bob")
        assert refused.status_code == 403, what
        assert "no character in this campaign" in refused.json()["error"]["message"]
    r = await table.ask("POST", f"/campaigns/{c.campaign_id}/dry-run", "bob", json={"intent": "x"})
    assert r.status_code == 403
    log = f"/worlds/{c.world_id}/log"
    assert (await table.ask("GET", log, "ada")).status_code == 200
    assert (await table.ask("GET", log, "bob")).status_code == 403


async def test_who_played_a_story_still_reads_it_once_it_has_ended(table: _Table) -> None:
    c = await table.campaign("ada", "Ada")
    await table.store.end_campaign(c.campaign_id, f"end-{new_id()}")
    path = f"/campaigns/{c.campaign_id}/chronicle"
    assert (await table.ask("GET", path, "ada")).status_code == 200


async def test_a_minted_token_opens_only_its_own_campaign(table: _Table) -> None:
    hers, his = await table.campaign("ada", "Ada"), await table.campaign("bob", "Bob")
    r = await table.ask(
        "POST", f"/campaigns/{hers.campaign_id}/tokens", "op", json={"participant": "ada"}
    )
    token = r.json()["token"]
    for what in READS:
        assert (
            await table.ask("GET", f"/campaigns/{hers.campaign_id}/{what}", token)
        ).status_code == 200, what
        assert (
            await table.ask("GET", f"/campaigns/{his.campaign_id}/{what}", token)
        ).status_code == 403, what
    # it can't seat itself in another, start one, or see the others listed
    join = {"participant": "ada", "new_pc_name": "Mole"}
    r = await table.ask("POST", f"/campaigns/{his.campaign_id}/join", token, json=join)
    assert r.status_code == 403
    r = await table.ask("POST", f"/worlds/{his.world_id}/campaigns", token, json=join)
    assert r.status_code == 403
    listed = (await table.ask("GET", "/campaigns", token)).json()
    assert [c["campaign_id"] for c in listed] == [hers.campaign_id]


async def test_the_play_socket_is_for_who_plays_here(table: _Table) -> None:
    c = await table.campaign("ada", "Ada")

    def connect(token: str, **headers: str) -> int | None:
        client = TestClient(table.app)  # not entered: its own loop never touches the pool
        url = f"/campaigns/{c.campaign_id}/play?token={token}"
        with (
            client.websocket_connect(url, headers=headers) as ws,
            pytest.raises(WebSocketDisconnect) as closed,
        ):
            ws.receive_json()
        return closed.value.code

    # a page on another origin is refused before anything is read
    assert await asyncio.to_thread(connect, "ada", origin="https://evil.example") == 4403


async def test_a_dry_run_doesnt_show_the_dice_to_come(store: PostgresEventStore) -> None:
    rules = UroPbtA()
    engine = Engine(store, ProviderRouter(bindings={}, default=StubProvider()), ruleset=rules)
    plan = BeatPlan(mechanics=[PlanMechanic(affordance="read_the_situation")])
    same = 0
    for seed in range(1, 13):
        w = await store.create_world(f"dice {new_id()}")
        c = await store.start_campaign(
            w.world_id,
            w.main_branch_id,
            participant_id="p1",
            new_pc_name="Ada",
            pc_sheet=rules.new_character(CharSpec(), Rng(0)),
            ruleset_id=rules.id,
            seed=seed,
        )
        shown = [
            e.payload["player_view"]
            for e in await engine.preview_beat(c, "p1", "I look.", plan=plan)
            if e.event_type == "CheckResolved"
        ]
        real = (await engine.run_beat(c, "p1", "I look.", plan=plan)).outcomes
        same += shown == [o.player_view for o in real]
    assert same < 6  # twelve rolls that agree would be the same stream


async def test_an_outcome_that_comes_to_nothing_commits_nothing(table: _Table) -> None:
    c = await table.campaign("ada", "Ada")
    before = await table.store.get_branch(c.branch_id)
    path = f"/campaigns/{c.campaign_id}/encounters/e:1/outcome"
    r = await table.ask("POST", path, "op", json={})
    assert r.status_code == 200, r.text
    after = await table.store.get_branch(c.branch_id)
    assert before is not None and after is not None
    assert (after.head_commit == before.head_commit) == (r.json()["commit_id"] is None)
    assert r.json()["committed_events"] > 0 or r.json()["commit_id"] is None
    assert (await table.ask("POST", path, "ada", json={})).status_code == 403


async def test_a_body_with_a_key_nothing_reads_is_refused(table: _Table) -> None:
    w = await table.store.create_world(f"strict {new_id()}")
    body = {"participant": "gm", "new_pc_name": "G", "own_brnch": True}
    r = await table.ask("POST", f"/worlds/{w.world_id}/campaigns", "op", json=body)
    assert r.status_code == 400
    message = r.json()["error"]["message"]
    assert "'own_brnch'" in message and "did you mean 'own_branch'" in message
    assert await table.store.list_campaigns(w.world_id) == []


async def test_every_refusal_has_one_shape(table: _Table) -> None:
    w = await table.store.create_world(f"shape {new_id()}")
    path = f"/worlds/{w.world_id}/campaigns"
    start = {"participant": "gm", "new_pc_name": "G"}
    for body, status, words in (
        ({**start, "ruleset": "nope"}, 400, "nope"),
        ({**start, "spec": {"zzz": 1}}, 400, ""),
        ({}, 400, "participant"),
        ([1], 422, ""),
    ):
        r = await table.ask("POST", path, "op", json=body)
        error = r.json()["error"]
        assert (r.status_code, error["status"]) == (status, status), r.text
        assert set(error) == {"status", "message", "problems"} and words in error["message"]
        assert not error["message"].startswith(('"', "'"))  # a KeyError's repr
        assert all(set(p) == {"loc", "message"} for p in error["problems"])
    assert (await table.ask("GET", "/nowhere", "op")).json()["error"]["status"] == 404


async def test_a_text_too_long_is_refused_before_it_is_kept(table: _Table) -> None:
    c = await table.campaign("ada", "Ada")
    long = "x" * (MAX_TEXT_CHARS + 1)
    r = await table.ask("POST", f"/campaigns/{c.campaign_id}/codex", "ada", json={"text": long})
    assert r.status_code == 400
    r = await table.ask("POST", f"/campaigns/{c.campaign_id}/dry-run", "ada", json={"intent": long})
    assert r.status_code == 400 and str(MAX_TEXT_CHARS) in r.json()["detail"]


def test_the_api_says_its_own_version_and_refusals() -> None:
    import uro_server

    deps = engine_deps(None, _Bare(), {})  # type: ignore[arg-type]
    spec = create_app(deps).openapi()
    assert spec["info"]["version"] == uro_server.__version__
    assert spec["components"]["schemas"]["CampaignIn"]["additionalProperties"] is False
    refused = spec["paths"]["/campaigns"]["get"]["responses"]["4XX"]
    assert "Refusal" in json.dumps(refused)


class _Bare:
    router = ProviderRouter(bindings={}, default=StubProvider())
