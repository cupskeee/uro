"""Phase 5 inc 5.1: the transport shell — token auth + broadcast-shaped WS play channel (docs/08).

The acceptance's leg (a): two clients (two tokens) attached to one campaign both receive the
SAME streamed beats. Tested with fake deps so the transport is exercised without a live DB/model
(the engine path is tested in uro-core).
"""

import io
import tempfile
import zipfile
from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any

import pytest
from fastapi import HTTPException
from starlette.testclient import TestClient
from starlette.websockets import WebSocketDisconnect
from uro_core.adapters.crypto import SecretsUnavailable, clean_secret
from uro_core.domain.events import BeatResolvedPayload
from uro_core.export import (
    BundleBranch,
    BundleCommit,
    BundleEvent,
    WorldBundle,
    stamp_chain,
    verify_bundle,
)
from uro_core.ports.model_registry import ModelConnection, ProviderCredential, RoleBinding
from uro_core.timeline.models import (
    Branch,
    BranchInfo,
    Campaign,
    LineageEntry,
    Marker,
    ParticipantNote,
    ThreadView,
    World,
)
from uro_server.app import ServerDeps, _safe_extract_pack, create_app
from uro_server.sessions import SessionHub

_TOKENS = {"tok-a": "player-1", "tok-b": "player-2"}


def _fake_deps() -> ServerDeps:
    async def campaign_exists(campaign_id: str) -> bool:
        return campaign_id == "camp-1"

    async def run_beat(campaign_id: str, participant: str, text: str) -> AsyncIterator[str]:
        for word in ("A ", "grim ", "tide ", "rises."):
            yield word

    return ServerDeps(
        resolve_participant=lambda token: _TOKENS.get(token),
        campaign_exists=campaign_exists,
        run_beat=run_beat,
    )


def _recv_until(ws: Any, target: str, cap: int = 25) -> list[dict[str, Any]]:
    msgs: list[dict[str, Any]] = []
    for _ in range(cap):
        m = ws.receive_json()
        msgs.append(m)
        if m.get("type") == target:
            return msgs
    raise AssertionError(f"never received {target!r}: {[m.get('type') for m in msgs]}")


def _recv_from(ws: Any, target: str, who: str, cap: int = 40) -> dict[str, Any]:
    """The next `target` frame about participant `who`, skipping other players' frames."""
    for _ in range(cap):
        m = ws.receive_json()
        if m.get("type") == target and m.get("participant_id") == who:
            return dict(m)
    raise AssertionError(f"never received {target!r} for {who}")


# --- broadcast fan-out (the multiplayer seam) ---


async def test_session_hub_fans_out_to_all_subscribers() -> None:
    hub = SessionHub()
    a, b = hub.subscribe("c"), hub.subscribe("c")
    other = hub.subscribe("d")
    await hub.publish("c", {"type": "beat_committed"})
    assert a.get_nowait()["type"] == "beat_committed"
    assert b.get_nowait()["type"] == "beat_committed"  # both connections got the SAME message
    assert other.empty()  # a different campaign is isolated
    assert hub.connections("c") == 2
    hub.unsubscribe("c", a)
    hub.unsubscribe("c", b)
    assert hub.connections("c") == 0


# --- the acceptance leg: two clients, one campaign, same beats ---


def test_two_clients_receive_the_same_beat() -> None:
    client = TestClient(create_app(_fake_deps()))
    with (
        client.websocket_connect("/campaigns/camp-1/play?token=tok-a") as a,
        client.websocket_connect("/campaigns/camp-1/play?token=tok-b") as b,
    ):
        a.send_json({"type": "intent", "text": "I scan the drowned pier"})
        msgs_a = _recv_until(a, "beat_committed")
        msgs_b = _recv_until(b, "beat_committed")

    def committed(msgs: list[dict[str, Any]]) -> dict[str, Any]:
        return next(m for m in msgs if m["type"] == "beat_committed")

    # BOTH clients saw the same committed beat — narration and the acting participant
    assert committed(msgs_a)["narration"] == "A grim tide rises."
    assert committed(msgs_b)["narration"] == "A grim tide rises."
    assert committed(msgs_b)["participant_id"] == "player-1"  # b sees a's beat (broadcast)
    # and both streamed the narration chunk-by-chunk
    assert [m for m in msgs_b if m["type"] == "narration_chunk"]


def test_healthz() -> None:
    assert TestClient(create_app(_fake_deps())).get("/healthz").json() == {"status": "ok"}


def _refusal(client: TestClient, url: str) -> int:
    """The code a refused play socket closes with. D-107: it is accepted first, so the code reaches
    the client (closed before accept, the ASGI server sent a bare HTTP 403 and browsers saw 1006);
    nothing arrives before the close."""
    with pytest.raises(WebSocketDisconnect) as excinfo, client.websocket_connect(url) as ws:
        ws.receive_json()
    return excinfo.value.code


def test_bad_token_is_refused_with_its_close_code() -> None:
    client = TestClient(create_app(_fake_deps()))
    assert _refusal(client, "/campaigns/camp-1/play?token=nope") == 4401  # unauthorized


def test_unknown_campaign_is_rejected() -> None:
    client = TestClient(create_app(_fake_deps()))
    assert _refusal(client, "/campaigns/nope/play?token=tok-a") == 4404  # no such campaign


# --- Chronicler mode: the outcome-bundle endpoint (D-25) ---


def test_outcome_endpoint_distills_the_bundle() -> None:
    recorded: dict[str, Any] = {}

    async def report_outcome(campaign_id: str, bundle: dict[str, Any]) -> dict[str, Any]:
        recorded["campaign"], recorded["bundle"] = campaign_id, bundle
        return {"committed_events": 4, "commit_id": "c:abc", "receipt": []}

    deps = _fake_deps()
    deps.report_outcome = report_outcome
    deps.is_admin = lambda t: t == "tok-a"
    resp = TestClient(create_app(deps)).post(
        "/campaigns/camp-1/encounters/e:battle-7/outcome?token=tok-a",
        json={
            "feats": [{"actor": "a:hero", "description": "split the champion"}],
            "witnesses": ["a:raider1"],
        },
    )
    assert resp.status_code == 200
    assert resp.json()["committed_events"] == 4
    assert recorded["bundle"]["encounter_id"] == "e:battle-7"  # path param injected into the bundle


def test_outcome_endpoint_is_the_operators() -> None:
    # D-141: an outcome kills people and records what is true. A player's token, their own
    # campaign's or not, never reaches the distiller.
    hit: dict[str, bool] = {}

    async def report_outcome(campaign_id: str, bundle: dict[str, Any]) -> dict[str, Any]:
        hit["reached"] = True
        return {"committed_events": 0, "commit_id": None, "receipt": []}

    deps = _fake_deps()
    deps.report_outcome = report_outcome
    deps.is_admin = lambda t: t == "tok-b"
    deps.token_campaign = lambda t: "camp-1" if t == "tok-a" else None  # tok-a minted for camp-1
    client = TestClient(create_app(deps))
    for campaign in ("camp-1", "camp-2"):
        r = client.post(f"/campaigns/{campaign}/encounters/e/outcome?token=tok-a", json={})
        assert r.status_code == 403 and "reached" not in hit
    r = client.post("/campaigns/camp-2/encounters/e/outcome?token=tok-b", json={})
    assert r.status_code == 200 and r.json()["commit_id"] is None


def test_outcome_endpoint_rejects_a_bad_token() -> None:
    resp = TestClient(create_app(_fake_deps())).post(
        "/campaigns/camp-1/encounters/e/outcome?token=nope", json={}
    )
    assert resp.status_code == 401  # an external resolver mutates state → must be authed


def test_outcome_endpoint_501_when_chronicler_disabled() -> None:
    deps = _fake_deps()
    deps.is_admin = lambda t: True
    resp = TestClient(create_app(deps)).post(  # an operator, but report_outcome=None
        "/campaigns/camp-1/encounters/e/outcome?token=tok-a", json={}
    )
    assert resp.status_code == 501


# --- Phase 6 (D-30) cross-phase seam (P6 x P5): per-campaign ruleset pin vs one-Engine server ---


def test_beat_failure_is_broadcast_not_a_ws_crash() -> None:
    # A beat that raises (e.g. a ruleset mismatch, a provider error) must degrade to a graceful
    # 'beat_failed' broadcast, keeping the session alive — not crash the WS connection.
    async def boom(campaign_id: str, participant: str, text: str):  # type: ignore[no-untyped-def]
        raise RuntimeError("kaboom")
        yield ""  # pragma: no cover — makes this an async generator

    async def campaign_exists(campaign_id: str) -> bool:
        return campaign_id == "camp-1"

    deps = ServerDeps(
        resolve_participant=lambda t: _TOKENS.get(t),
        campaign_exists=campaign_exists,
        run_beat=boom,
    )
    with TestClient(create_app(deps)).websocket_connect("/campaigns/camp-1/play?token=tok-a") as ws:
        _recv_until(ws, "participant_joined")
        ws.send_json({"type": "intent", "text": "I swing"})
        msgs = _recv_until(ws, "beat_failed")
        failed = msgs[-1]
        # Holistic review: the RAW exception ("kaboom") must NOT be fanned out to clients — a
        # generic reason is broadcast (info-disclosure fix); the detail is logged server-side.
        assert failed["error"] == "beat failed; nothing was saved" and failed["intent"] == "I swing"
        assert "kaboom" not in failed["error"]
        # the connection is still alive — another intent still gets a fresh beat_failed
        ws.send_json({"type": "intent", "text": "again"})
        assert _recv_until(ws, "beat_failed")[-1]["intent"] == "again"


async def test_engine_deps_plays_a_campaign_under_its_own_ruleset(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # One server hosts every ruleset (D-30): a campaign pinned to PbtA plays under PbtA on a server
    # started with uro-basic. This used to be refused ("one ruleset per server process").
    from uro_core.pipeline.engine import Engine
    from uro_core.providers.adapters.stub import StubProvider
    from uro_core.providers.router import ProviderRouter
    from uro_core.rulesets.uro_basic import UroBasic
    from uro_core.timeline.models import Campaign, RulesetPin
    from uro_server.app import engine_deps

    pins = {"camp-1": "uro-pbta", "camp-2": "", "camp-3": "srd51"}

    class _FakeStore:
        async def get_campaign(self, campaign_id: str) -> Campaign:
            return Campaign(
                campaign_id=campaign_id, world_id="w", branch_id="b", ruleset_id=pins[campaign_id]
            )

        async def world_ruleset(self, branch_id: str) -> RulesetPin:
            return RulesetPin()  # a world declaring no ruleset or settings

    played: list[tuple[str, int]] = []

    async def fake_stream(self: Engine, campaign: Campaign, participant: str, text: str, **kw: Any):  # type: ignore[no-untyped-def]
        played.append((self.ruleset_id, id(self)))
        yield "ok"

    monkeypatch.setattr(Engine, "run_beat_stream", fake_stream)
    store = _FakeStore()
    engine = Engine(store, ProviderRouter(bindings={}, default=StubProvider()), ruleset=UroBasic())  # type: ignore[arg-type]
    deps = engine_deps(store, engine, _TOKENS)  # type: ignore[arg-type]

    for campaign in ("camp-1", "camp-1", "camp-2"):
        assert [c async for c in deps.run_beat(campaign, "player-1", "x")] == ["ok"]
    assert [rid for rid, _ in played] == ["uro-pbta", "uro-pbta", "uro-basic"]
    assert played[0][1] == played[1][1]  # the PbtA sibling is built once and reused
    assert played[2][1] == id(engine)  # unpinned → the process's own engine
    with pytest.raises(ValueError, match="srd51"):  # a ruleset this build doesn't have
        async for _ in deps.run_beat("camp-3", "player-1", "x"):
            pass

    # Review: a campaign naming no ruleset (and a world naming none) plays the SERVER's default —
    # `uro serve --ruleset uro-pbta` — not uro-basic.
    from uro_core.rulesets.uro_pbta import UroPbtA

    played.clear()
    pbta_server = Engine(
        store, ProviderRouter(bindings={}, default=StubProvider()), ruleset=UroPbtA()
    )  # type: ignore[arg-type]
    pbta_deps = engine_deps(store, pbta_server, _TOKENS)  # type: ignore[arg-type]
    assert [c async for c in pbta_deps.run_beat("camp-2", "player-1", "x")] == ["ok"]
    assert played == [("uro-pbta", id(pbta_server))]


# --- Phase 7 (OQ-7 → D-31): PartyArbiter round-robin over the WS play channel ---


def test_party_arbiter_round_robin_over_the_ws_channel() -> None:
    # Two connected participants share one campaign; free-roam turns rotate round-robin. The
    # holder's intent runs; an out-of-turn intent is told NOT_YOUR_TURN (not rejected); the token
    # rotates on beat_committed. Read all broadcasts off ONE socket (fan-out reaches both).
    from uro_core.session import PartyArbiter

    app = create_app(_fake_deps(), arbiter=PartyArbiter())
    client = TestClient(app)
    with (
        client.websocket_connect("/campaigns/camp-1/play?token=tok-a") as a,  # player-1 joins first
        client.websocket_connect("/campaigns/camp-1/play?token=tok-b") as b,  # player-2 second
    ):
        _recv_until(a, "participant_joined")  # a sees its own join
        _recv_until(a, "participant_joined")  # ...and player-2's join → roster [player-1, player-2]

        # player-2 acts out of turn (player-1 holds) → NOT_YOUR_TURN, no beat
        b.send_json({"type": "intent", "text": "me first"})
        nyt = _recv_until(a, "not_your_turn")[-1]
        assert nyt["participant_id"] == "player-2"

        # player-1 (the holder) acts → a beat commits, and the token rotates to player-2
        a.send_json({"type": "intent", "text": "my turn"})
        assert _recv_until(a, "beat_committed")[-1]["participant_id"] == "player-1"

        # now player-2 holds → their intent runs
        b.send_json({"type": "intent", "text": "now me"})
        assert _recv_until(a, "beat_committed")[-1]["participant_id"] == "player-2"


# --- D-38 (#9): arbiter shapes beyond round-robin — non-canon lane + proposal-window + vote ---


def test_table_talk_fans_out_without_ever_committing_a_beat() -> None:
    # INC-1: the non-canon coordination lane broadcasts to the whole session and NEVER calls
    # run_beat — the SOLE path to append_beat. That run_beat is untouched IS the structural
    # non-canon guarantee (no branch-head move, no event, no commit can happen).
    calls: list[str] = []

    async def run_beat(campaign_id: str, participant: str, text: str):  # type: ignore[no-untyped-def]
        calls.append(text)
        yield "narr"

    async def campaign_exists(campaign_id: str) -> bool:
        return campaign_id == "camp-1"

    deps = ServerDeps(
        resolve_participant=lambda t: _TOKENS.get(t),
        campaign_exists=campaign_exists,
        run_beat=run_beat,
    )
    client = TestClient(create_app(deps))
    with (
        client.websocket_connect("/campaigns/camp-1/play?token=tok-a") as a,
        client.websocket_connect("/campaigns/camp-1/play?token=tok-b") as b,
    ):
        _recv_until(a, "participant_joined")
        a.send_json({"type": "table_talk", "text": "we should split up"})
        tt = _recv_until(b, "table_talk")[-1]  # the OTHER client received it (broadcast fan-out)
        assert tt["participant_id"] == "player-1" and tt["text"] == "we should split up"
    assert calls == []  # run_beat NEVER ran → no beat, no append_beat, no commit (structural)


def test_proposal_window_surfaces_a_non_holder_intent_as_a_proposal() -> None:
    # INC-2 (G-10): a non-holder's intent becomes a first-class PROPOSAL (not a silent
    # not_your_turn, not a rejection, and NOT a beat); the holder enacts it as an ordinary beat.
    from uro_core.session import ProposalWindowArbiter

    client = TestClient(create_app(_fake_deps(), arbiter=ProposalWindowArbiter()))
    with (
        client.websocket_connect("/campaigns/camp-1/play?token=tok-a") as a,  # player-1 holds
        client.websocket_connect("/campaigns/camp-1/play?token=tok-b") as b,  # player-2
    ):
        _recv_until(a, "participant_joined")
        _recv_until(a, "participant_joined")  # roster [player-1, player-2]
        b.send_json({"type": "intent", "text": "we should bribe the guard"})
        msgs = _recv_until(a, "proposal_opened")
        pr = msgs[-1]
        assert pr["participant_id"] == "player-2" and pr["text"] == "we should bribe the guard"
        assert not any(m["type"] == "beat_started" for m in msgs)  # a proposal is NOT a beat
        # the holder enacts → an ordinary beat commits, the token rotates
        a.send_json({"type": "intent", "text": "I bribe the guard"})
        assert _recv_until(a, "beat_committed")[-1]["participant_id"] == "player-1"
        # now player-2 holds → their intent runs as a real beat (proposal-window keeps round-robin)
        b.send_json({"type": "intent", "text": "now me"})
        assert _recv_until(a, "beat_committed")[-1]["participant_id"] == "player-2"


def test_vote_tallies_on_the_lane_and_decides_without_burning_a_beat() -> None:
    # INC-3 (G-11): votes ride the non-canon lane; the tally is server-side (session-only); a
    # decided vote is announced but NOT auto-enacted (take_pending deferred) — no beat is burned.
    from uro_core.session import VoteArbiter

    client = TestClient(create_app(_fake_deps(), arbiter=VoteArbiter()))
    with (
        client.websocket_connect("/campaigns/camp-1/play?token=tok-a") as a,
        client.websocket_connect("/campaigns/camp-1/play?token=tok-b") as b,
    ):
        _recv_until(a, "participant_joined")
        _recv_until(a, "participant_joined")  # roster [player-1, player-2]
        a.send_json({"type": "vote", "choice": "go loud"})
        assert _recv_until(a, "vote_tally")[-1]["tally"] == {"go loud": 1}  # 1/2, no decision yet
        b.send_json({"type": "vote", "choice": "go loud"})
        msgs = _recv_until(a, "vote_decided")
        assert msgs[-1]["choice"] == "go loud"  # 2-0 → decided
        assert not any(m["type"] == "beat_started" for m in msgs)  # no vote burned a beat


def test_vote_on_a_non_vote_arbiter_gets_feedback_not_silence() -> None:
    # Review fix: the CLI advertises /vote unconditionally, but a non-VoteCoordinator arbiter (the
    # default party) can't tally — the server must say so, not silently swallow the frame.
    from uro_core.session import PartyArbiter

    client = TestClient(create_app(_fake_deps(), arbiter=PartyArbiter()))
    with client.websocket_connect("/campaigns/camp-1/play?token=tok-a") as a:
        _recv_until(a, "participant_joined")
        a.send_json({"type": "vote", "choice": "go loud"})
        assert _recv_until(a, "vote_unsupported")[-1]["participant_id"] == "player-1"


def test_vote_resolves_when_the_last_holdout_disconnects() -> None:
    # Review liveness fix: two of three vote the same, the third leaves without voting → the round
    # is now complete; the server recomputes on disconnect (resolve_pending) and broadcasts the
    # decision, instead of the round silently never resolving.
    from uro_core.session import VoteArbiter

    _THREE = {"tok-a": "player-1", "tok-b": "player-2", "tok-c": "player-3"}

    async def campaign_exists(campaign_id: str) -> bool:
        return campaign_id == "camp-1"

    async def run_beat(campaign_id: str, participant: str, text: str):  # type: ignore[no-untyped-def]
        yield "narr"

    deps = ServerDeps(
        resolve_participant=lambda t: _THREE.get(t),
        campaign_exists=campaign_exists,
        run_beat=run_beat,
    )
    client = TestClient(create_app(deps, arbiter=VoteArbiter()))
    with (
        client.websocket_connect("/campaigns/camp-1/play?token=tok-a") as a,
        client.websocket_connect("/campaigns/camp-1/play?token=tok-b") as b,
        client.websocket_connect("/campaigns/camp-1/play?token=tok-c") as c,
    ):
        for _ in range(3):
            _recv_until(a, "participant_joined")  # roster [player-1, player-2, player-3]
        a.send_json({"type": "vote", "choice": "flee"})
        _recv_until(a, "vote_tally")
        b.send_json({"type": "vote", "choice": "flee"})
        _recv_until(a, "vote_tally")  # 2/3 — undecided, waiting on player-3
        c.close()  # the last holdout leaves without voting → the round is now 2/2 complete
        assert _recv_until(a, "vote_decided")[-1]["choice"] == "flee"


# --- D-39 (#10): the runtime token registry (durable, hashed, revocable, off the branch axis) ---


class _Seated:
    """A store whose every participant has a character in every campaign."""

    async def has_seat(self, campaign_id: str, participant_id: str) -> bool:
        return True


class _FakeTokenStore:
    """In-memory SessionTokenStore for the registry unit test — mirrors the durable 018 table."""

    def __init__(self) -> None:
        self.rows: dict[str, tuple[str, str, bool]] = {}  # hash → (participant, campaign, revoked)

    async def mint_token(self, token_hash: str, participant_id: str, campaign_id: str) -> None:
        self.rows[token_hash] = (participant_id, campaign_id, False)

    async def revoke_token(self, token_hash: str) -> bool:
        row = self.rows.get(token_hash)
        if row is not None and not row[2]:
            self.rows[token_hash] = (row[0], row[1], True)
            return True
        return False

    async def list_session_tokens(self) -> list[tuple[str, str, str]]:
        return [(h, p, c) for h, (p, c, revoked) in self.rows.items() if not revoked]


async def test_token_registry_mint_resolve_revoke_and_scope() -> None:
    from uro_server.sessions import TokenRegistry

    # "op" is the operator (admin) tier; "pleb" is a plain player token — NOT admin (D-39 review)
    reg = TokenRegistry(_FakeTokenStore(), {"op": "gm", "pleb": "carol"}, admin_tokens={"op"})
    assert reg.resolve("op") == "gm" and reg.is_admin("op")
    assert reg.resolve("pleb") == "carol" and not reg.is_admin("pleb")  # a plain peer is not admin
    tok = await reg.mint("bob", "camp-1")
    assert reg.resolve(tok) == "bob" and not reg.is_admin(tok)  # minted → resolves, NOT admin
    assert reg.campaign_of(tok) == "camp-1"  # minted tokens are campaign-scoped
    assert reg.campaign_of("op") is None  # a static/operator token is server-wide (unscoped)
    assert await reg.revoke(tok) is True
    assert reg.resolve(tok) is None  # revoked → denied


async def test_token_registry_stores_only_the_hash_and_survives_a_restart() -> None:
    import hashlib

    from uro_server.sessions import TokenRegistry

    store = _FakeTokenStore()
    tok = await TokenRegistry(store, {}).mint("bob", "camp-1")
    # only sha256(token) is persisted — never the plaintext
    assert list(store.rows.keys()) == [hashlib.sha256(tok.encode()).hexdigest()]
    # a FRESH registry (a server restart) with a cold cache hydrates from the store and resolves it
    reg2 = TokenRegistry(store, {})
    assert reg2.resolve(tok) is None  # cold before hydrate
    await reg2.hydrate()
    assert reg2.resolve(tok) == "bob"  # durable across a restart


def test_ws_rejects_a_token_scoped_to_another_campaign() -> None:
    # D-39 review: a MINTED token is campaign-scoped; using it on ANOTHER campaign's play channel is
    # rejected before accept (cross-campaign PC hijack). A static/operator token (token_campaign
    # None) is intentionally server-wide and unaffected.
    async def campaign_exists(campaign_id: str) -> bool:
        return campaign_id in ("camp-1", "camp-2")

    async def run_beat(campaign_id: str, participant: str, text: str):  # type: ignore[no-untyped-def]
        yield "x"

    deps = ServerDeps(
        resolve_participant=lambda t: "bob" if t == "bob-tok" else None,
        campaign_exists=campaign_exists,
        run_beat=run_beat,
        token_campaign=lambda t: "camp-1" if t == "bob-tok" else None,  # bob-tok minted for camp-1
    )
    client = TestClient(create_app(deps))
    with client.websocket_connect("/campaigns/camp-1/play?token=bob-tok") as ws:
        _recv_until(ws, "participant_joined")  # works on its OWN campaign
    # rejected on a DIFFERENT campaign
    assert _refusal(client, "/campaigns/camp-2/play?token=bob-tok") == 4403


# --- BE-1 (#33): GET /worlds/{w}/branches — the branch-list read (docs/18 B3, D-44) ---


class _FakeBranchStore:
    """Minimal EngineStore stand-in for the branch-list read — no live DB (mirrors the
    management-GET fake idiom). Only the four methods the endpoint calls."""

    def __init__(self, *, world_exists: bool = True) -> None:
        self._world_exists = world_exists

    async def get_world(self, world_id: str) -> World | None:
        if not self._world_exists:
            return None
        return World(world_id=world_id, name="Ashfall", main_branch_id="b:main")

    async def list_branches(self, world_id: str) -> list[BranchInfo]:
        return [
            BranchInfo(
                branch_id="b:main", world_id=world_id, name="main", head_commit="c:7", head_depth=7
            ),
            BranchInfo(
                branch_id="b:whatif",
                world_id=world_id,
                name="what-if",
                head_commit="c:9",
                forked_from="c:3",
                head_depth=5,
            ),
        ]

    async def current_world_time_batch(self, branch_ids: list[str]) -> dict[str, int]:
        return {"b:whatif": 365}  # b:main is ABSENT → the endpoint must default it to 0

    async def list_markers(self, world_id: str) -> list[Marker]:
        return [Marker(marker_id="m:1", world_id=world_id, name="pre-strike", commit_id="c:3")]


def test_list_world_branches_returns_branches_markers_and_the_in_fiction_day() -> None:
    deps = _fake_deps()
    deps.store = _FakeBranchStore()  # type: ignore[assignment]
    body = TestClient(create_app(deps)).get("/worlds/w:1/branches?token=tok-a").json()

    assert [b["name"] for b in body["branches"]] == ["main", "what-if"]
    main, whatif = body["branches"]
    # the in-fiction day is merged in; an absent branch defaults to 0
    assert main["world_day"] == 0 and main["forked_from"] is None and main["head_depth"] == 7
    assert whatif["world_day"] == 365 and whatif["forked_from"] == "c:3"
    assert [m["name"] for m in body["markers"]] == ["pre-strike"]


def test_list_world_branches_404_for_an_unknown_world() -> None:
    deps = _fake_deps()
    deps.store = _FakeBranchStore(world_exists=False)  # type: ignore[assignment]
    assert TestClient(create_app(deps)).get("/worlds/nope/branches?token=tok-a").status_code == 404


def test_list_world_branches_401_without_a_valid_token() -> None:
    # _auth fires before the store is touched → a bad token is 401 even for an existing world
    deps = _fake_deps()
    deps.store = _FakeBranchStore()  # type: ignore[assignment]
    assert TestClient(create_app(deps)).get("/worlds/w:1/branches?token=nope").status_code == 401


def test_list_world_branches_501_when_the_management_surface_is_disabled() -> None:
    # _fake_deps() leaves store=None → _mgmt() raises 501 (authed, but no store wired)
    resp = TestClient(create_app(_fake_deps())).get("/worlds/w:1/branches?token=tok-a")
    assert resp.status_code == 501


def test_a_failed_beat_still_rotates_the_party_token() -> None:
    # cross-phase review: a deterministically-failing turn-holder must NOT wedge the party — the
    # token still rotates on beat_failed, so the next participant can act.
    from uro_core.session import PartyArbiter

    async def always_fail(campaign_id: str, participant: str, text: str):  # type: ignore[no-untyped-def]
        raise RuntimeError("boom")
        yield ""  # pragma: no cover — makes this an async generator

    async def campaign_exists(campaign_id: str) -> bool:
        return campaign_id == "camp-1"

    deps = ServerDeps(
        resolve_participant=lambda t: _TOKENS.get(t),
        campaign_exists=campaign_exists,
        run_beat=always_fail,
    )
    app = create_app(deps, arbiter=PartyArbiter())
    client = TestClient(app)
    with (
        client.websocket_connect("/campaigns/camp-1/play?token=tok-a") as a,  # player-1 (holder)
        client.websocket_connect("/campaigns/camp-1/play?token=tok-b") as b,  # player-2
    ):
        _recv_until(a, "participant_joined")
        _recv_until(a, "participant_joined")
        # player-1 (holder) submits → beat FAILS; the token must rotate to player-2 anyway
        a.send_json({"type": "intent", "text": "boom"})
        assert _recv_until(a, "beat_failed")[-1]["participant_id"] == "player-1"
        # player-2 now holds → their intent runs (also fails) — NOT a not_your_turn (rotation held)
        b.send_json({"type": "intent", "text": "boom"})
        assert _recv_until(a, "beat_failed")[-1]["participant_id"] == "player-2"


# --- BE-2 (#34) + BE-3 (#35): fork / marker-create (operator-tier, D-44) + log (read) ---


class _FakeTimelineStore(_Seated):
    """EngineStore stand-in for the BE-2/BE-3 timeline endpoints — no live DB. Error knobs let a
    test drive fork_branch/create_marker's ValueError(dup)/KeyError(bad ref) paths into 400s."""

    def __init__(
        self,
        *,
        world_exists: bool = True,
        branch_exists: bool = True,
        fork_error: Exception | None = None,
        marker_error: Exception | None = None,
    ) -> None:
        self._world_exists = world_exists
        self._branch_exists = branch_exists
        self._fork_error = fork_error
        self._marker_error = marker_error
        self.forked: tuple[str, str, str] | None = None  # (world_id, from_ref, name)

    async def get_world(self, world_id: str) -> World | None:
        if not self._world_exists:
            return None
        return World(world_id=world_id, name="Ashfall", main_branch_id="b:main")

    async def list_campaigns(self, world_id: str | None = None) -> list[Campaign]:
        return [Campaign(campaign_id="camp-1", world_id="w:1", branch_id="b:main")]

    async def get_branch_by_name(self, world_id: str, name: str) -> BranchInfo | None:
        if not self._branch_exists or name.startswith("b:"):  # an id is no branch's name
            return None
        return BranchInfo(
            branch_id="b:main", world_id=world_id, name=name, head_commit="c:7", head_depth=3
        )

    async def get_branch(self, branch_id: str) -> BranchInfo | None:
        if not self._branch_exists or branch_id != "b:main":
            return None
        return BranchInfo(
            branch_id="b:main", world_id="w:1", name="main", head_commit="c:7", head_depth=3
        )

    async def fork_branch(self, world_id: str, from_ref: str, name: str) -> Branch:
        if self._fork_error is not None:
            raise self._fork_error
        self.forked = (world_id, from_ref, name)
        return Branch(
            branch_id="b:fork", world_id=world_id, name=name, head_commit="c:3", forked_from="c:3"
        )

    async def create_marker(self, world_id: str, name: str, branch_id: str) -> Marker:
        if self._marker_error is not None:
            raise self._marker_error
        return Marker(marker_id="m:1", world_id=world_id, name=name, commit_id="c:7")

    async def lineage(self, branch_id: str, limit: int = 50) -> list[LineageEntry]:
        return [
            LineageEntry(
                commit_id="c:7",
                depth=3,
                event_types=["BeatResolved"],
                summary="I open the door",
                markers=["pre-strike"],
            ),
            LineageEntry(
                commit_id="c:0",
                depth=0,
                event_types=["WorldGenesis"],
                summary="genesis",
                markers=[],
            ),
        ]


def _operator_deps(store: object) -> ServerDeps:
    """A fake-deps with a wired store where tok-a is the OPERATOR (tok-b a plain player)."""
    deps = _fake_deps()
    deps.store = store  # type: ignore[assignment]
    deps.is_admin = lambda t: t == "tok-a"
    return deps


# BE-2: fork


def test_fork_branch_operator_can_fork_from_a_ref() -> None:
    store = _FakeTimelineStore()
    resp = TestClient(create_app(_operator_deps(store))).post(
        "/worlds/w:1/branches?token=tok-a", json={"from_ref": "pre-strike", "name": "what-if"}
    )
    assert resp.status_code == 200
    body = resp.json()
    assert body["branch_id"] == "b:fork" and body["forked_from"] == "c:3"
    assert store.forked == ("w:1", "pre-strike", "what-if")  # the ref passed straight through


def test_fork_branch_403_for_a_plain_player_token() -> None:
    # D-44: a fork is a structural write → operator-only. tok-b resolves but is NOT admin.
    resp = TestClient(create_app(_operator_deps(_FakeTimelineStore()))).post(
        "/worlds/w:1/branches?token=tok-b", json={"from_ref": "pre-strike", "name": "x"}
    )
    assert resp.status_code == 403


def test_fork_branch_401_without_a_valid_token() -> None:
    resp = TestClient(create_app(_operator_deps(_FakeTimelineStore()))).post(
        "/worlds/w:1/branches?token=nope", json={"from_ref": "pre-strike", "name": "x"}
    )
    assert resp.status_code == 401


def test_fork_branch_404_for_an_unknown_world() -> None:
    resp = TestClient(create_app(_operator_deps(_FakeTimelineStore(world_exists=False)))).post(
        "/worlds/nope/branches?token=tok-a", json={"from_ref": "pre-strike", "name": "x"}
    )
    assert resp.status_code == 404


def test_fork_branch_400_on_a_duplicate_name() -> None:
    # fork_branch re-raises the UNIQUE violation as a ValueError → 400 (not a raw 500)
    store = _FakeTimelineStore(fork_error=ValueError("branch 'main' already exists in this world"))
    resp = TestClient(create_app(_operator_deps(store))).post(
        "/worlds/w:1/branches?token=tok-a", json={"from_ref": "pre-strike", "name": "main"}
    )
    assert resp.status_code == 400


def test_fork_branch_400_on_an_unknown_ref() -> None:
    # resolve_ref raises KeyError for a bad marker/commit — must be caught into a 400, not a 500
    store = _FakeTimelineStore(fork_error=KeyError("no marker or commit 'ghost' in world"))
    resp = TestClient(create_app(_operator_deps(store))).post(
        "/worlds/w:1/branches?token=tok-a", json={"from_ref": "ghost", "name": "x"}
    )
    assert resp.status_code == 400


# BE-3: marker create


def test_create_marker_operator_names_a_branch_head() -> None:
    resp = TestClient(create_app(_operator_deps(_FakeTimelineStore()))).post(
        "/worlds/w:1/markers?token=tok-a", json={"name": "pre-strike"}
    )
    assert resp.status_code == 200
    assert resp.json() == {
        "marker_id": "m:1",
        "world_id": "w:1",
        "name": "pre-strike",
        "commit_id": "c:7",
    }


def test_create_marker_403_for_a_plain_player_token() -> None:
    resp = TestClient(create_app(_operator_deps(_FakeTimelineStore()))).post(
        "/worlds/w:1/markers?token=tok-b", json={"name": "x"}
    )
    assert resp.status_code == 403


def test_create_marker_404_for_an_unknown_branch() -> None:
    resp = TestClient(create_app(_operator_deps(_FakeTimelineStore(branch_exists=False)))).post(
        "/worlds/w:1/markers?token=tok-a", json={"name": "x", "branch": "ghost"}
    )
    assert resp.status_code == 404


def test_create_marker_400_on_a_duplicate_name() -> None:
    store = _FakeTimelineStore(marker_error=ValueError("marker 'x' already exists in this world"))
    resp = TestClient(create_app(_operator_deps(store))).post(
        "/worlds/w:1/markers?token=tok-a", json={"name": "x"}
    )
    assert resp.status_code == 400


# BE-3: log (a plain read — D-44 keeps reads open, so a NON-operator token works)


def test_world_log_is_a_read_for_who_plays_on_the_branch() -> None:
    resp = TestClient(create_app(_operator_deps(_FakeTimelineStore()))).get(
        "/worlds/w:1/log?token=tok-b"  # tok-b is NOT an operator, but plays on this branch
    )
    assert resp.status_code == 200
    body = resp.json()
    assert body["head_depth"] == 3
    assert [e["commit_id"] for e in body["entries"]] == ["c:7", "c:0"]  # head→genesis
    assert body["entries"][0]["markers"] == ["pre-strike"]


def test_world_log_takes_a_branch_id_as_well_as_a_name() -> None:
    client = TestClient(create_app(_operator_deps(_FakeTimelineStore())))
    by_id = client.get("/worlds/w:1/log?token=tok-b&branch=b:main").json()
    assert by_id["branch"] == "main" and by_id["branch_id"] == "b:main"
    assert by_id == client.get("/worlds/w:1/log?token=tok-b&branch=main").json()
    # an id from another world, or no branch's id, is no such branch
    assert client.get("/worlds/w:2/log?token=tok-b&branch=b:main").status_code == 404
    assert client.get("/worlds/w:1/log?token=tok-b&branch=b:other").status_code == 404


def test_world_log_404_for_an_unknown_branch() -> None:
    resp = TestClient(create_app(_operator_deps(_FakeTimelineStore(branch_exists=False)))).get(
        "/worlds/w:1/log?token=tok-a&branch=ghost"
    )
    assert resp.status_code == 404


# --- BE-4 (#36): raw event log + commit detail — OPERATOR-only observability (D-45) ---


class _FakeEventStore:
    """EngineStore stand-in for the BE-4 event-inspector reads (no live DB)."""

    def __init__(
        self, *, world_exists: bool = True, branch_exists: bool = True, commit_exists: bool = True
    ) -> None:
        self._world_exists = world_exists
        self._branch_exists = branch_exists
        self._commit_exists = commit_exists
        self.filters: dict[str, object] = {}

    async def get_world(self, world_id: str) -> World | None:
        if not self._world_exists:
            return None
        return World(world_id=world_id, name="Ashfall", main_branch_id="b:main")

    async def get_branch_by_name(self, world_id: str, name: str) -> BranchInfo | None:
        if not self._branch_exists:
            return None
        return BranchInfo(
            branch_id="b:main", world_id=world_id, name=name, head_commit="c:7", head_depth=3
        )

    async def get_branch(self, branch_id: str) -> BranchInfo | None:
        return None

    async def branch_events(
        self,
        branch_id: str,
        *,
        event_type: str | None = None,
        entity_ref: str | None = None,
        caused_by: str | None = None,
        limit: int = 50,
    ) -> list[BundleEvent]:
        self.filters = {
            "event_type": event_type,
            "entity_ref": entity_ref,
            "caused_by": caused_by,
            "limit": limit,
        }
        return [
            BundleEvent(
                event_id="e:1",
                seq=0,
                event_type="ClaimRecorded",
                entity_refs=["a:hero"],
                caused_by={"kind": "player_action"},
                payload={"truth": True},
            )
        ]

    async def resolve_ref(self, world_id: str, ref: str) -> str:
        if not self._commit_exists:
            raise KeyError(ref)
        return ref

    async def commit_detail(self, world_id: str, commit_id: str) -> BundleCommit | None:
        if not self._commit_exists:
            return None
        return BundleCommit(
            commit_id=commit_id,
            parent_id="c:0",
            depth=1,
            commit_hash="h:1",
            events=[
                BundleEvent(
                    event_id="e:1",
                    seq=0,
                    event_type="WorldGenesis",
                    caused_by={"kind": "system"},
                    payload={},
                )
            ],
        )


def test_world_events_operator_sees_the_raw_log_and_filters_pass_through() -> None:
    store = _FakeEventStore()
    resp = TestClient(create_app(_operator_deps(store))).get(
        "/worlds/w:1/events?token=tok-a&type=ClaimRecorded&entity_ref=a:hero"
        "&caused_by=player_action&limit=10"
    )
    assert resp.status_code == 200
    body = resp.json()
    assert body["events"][0]["event_type"] == "ClaimRecorded"
    assert body["events"][0]["payload"] == {"truth": True}  # the raw (omniscient) payload
    assert store.filters == {
        "event_type": "ClaimRecorded",
        "entity_ref": "a:hero",
        "caused_by": "player_action",
        "limit": 10,
    }


def test_world_events_403_for_a_plain_player_token() -> None:
    # D-45: the raw event log carries omniscient truth → operator-only, never a player read
    resp = TestClient(create_app(_operator_deps(_FakeEventStore()))).get(
        "/worlds/w:1/events?token=tok-b"
    )
    assert resp.status_code == 403


def test_world_events_401_without_a_valid_token() -> None:
    resp = TestClient(create_app(_operator_deps(_FakeEventStore()))).get(
        "/worlds/w:1/events?token=nope"
    )
    assert resp.status_code == 401


def test_world_events_404_for_unknown_world_and_branch() -> None:
    no_world = TestClient(create_app(_operator_deps(_FakeEventStore(world_exists=False))))
    assert no_world.get("/worlds/nope/events?token=tok-a").status_code == 404
    no_branch = TestClient(create_app(_operator_deps(_FakeEventStore(branch_exists=False))))
    assert no_branch.get("/worlds/w:1/events?token=tok-a&branch=ghost").status_code == 404


def test_commit_detail_operator_sees_a_commits_events() -> None:
    resp = TestClient(create_app(_operator_deps(_FakeEventStore()))).get(
        "/worlds/w:1/commits/c:7?token=tok-a"
    )
    assert resp.status_code == 200
    body = resp.json()
    assert body["commit_id"] == "c:7" and body["commit_hash"] == "h:1"
    assert body["events"][0]["event_type"] == "WorldGenesis"


def test_commit_detail_403_for_a_plain_player_token() -> None:
    resp = TestClient(create_app(_operator_deps(_FakeEventStore()))).get(
        "/worlds/w:1/commits/c:7?token=tok-b"
    )
    assert resp.status_code == 403


def test_commit_detail_404_for_an_unknown_commit() -> None:
    resp = TestClient(create_app(_operator_deps(_FakeEventStore(commit_exists=False)))).get(
        "/worlds/w:1/commits/ghost?token=tok-a"
    )
    assert resp.status_code == 404


# --- BE-5 (#37): dry-run (intent-only, D-37) + consistency (T2 proxy) ---


def test_dry_run_returns_the_would_be_events_and_commits_nothing() -> None:
    seen: dict[str, str] = {}

    async def fake_preview(campaign_id: str, participant: str, intent: str) -> list[dict[str, Any]]:
        if campaign_id != "camp-1":
            raise HTTPException(status_code=404, detail="no such campaign")
        seen["participant"], seen["intent"] = participant, intent
        from uro_core.domain.events import claim_recorded

        return [  # what the engine returns: whole DomainEvent dumps
            claim_recorded(claim_id="c:1", statement=intent, subject_refs=["a:hero"]).model_dump()
        ]

    deps = _fake_deps()
    deps.preview_beat = fake_preview
    resp = TestClient(create_app(deps)).post(
        "/campaigns/camp-1/dry-run?token=tok-a", json={"intent": "I bribe the guard"}
    )
    assert resp.status_code == 200
    (event,) = resp.json()["events"]
    assert (
        event["event_type"] == "ClaimRecorded"
        and event["payload"]["statement"] == "I bribe the guard"
    )
    assert "pass" in event["caused_by"] and "history_pass" not in event["caused_by"]  # docs/12 wire
    assert seen == {"participant": "player-1", "intent": "I bribe the guard"}  # token→participant


def test_dry_run_401_without_a_valid_token() -> None:
    # _auth fires before the preview/None check → a bad token is 401 regardless
    resp = TestClient(create_app(_fake_deps())).post(
        "/campaigns/camp-1/dry-run?token=nope", json={"intent": "x"}
    )
    assert resp.status_code == 401


def test_dry_run_501_when_preview_is_disabled() -> None:
    # _fake_deps() leaves preview_beat=None
    resp = TestClient(create_app(_fake_deps())).post(
        "/campaigns/camp-1/dry-run?token=tok-a", json={"intent": "x"}
    )
    assert resp.status_code == 501


def test_dry_run_400_on_an_empty_intent() -> None:
    async def fake_preview(campaign_id: str, participant: str, intent: str) -> list[dict[str, Any]]:
        return []

    deps = _fake_deps()
    deps.preview_beat = fake_preview
    resp = TestClient(create_app(deps)).post(
        "/campaigns/camp-1/dry-run?token=tok-a", json={"intent": "   "}
    )
    assert resp.status_code == 400


def test_dry_run_404_for_an_unknown_campaign() -> None:
    async def fake_preview(campaign_id: str, participant: str, intent: str) -> list[dict[str, Any]]:
        raise HTTPException(status_code=404, detail="no such campaign")

    deps = _fake_deps()
    deps.preview_beat = fake_preview
    resp = TestClient(create_app(deps)).post(
        "/campaigns/nope/dry-run?token=tok-a", json={"intent": "x"}
    )
    assert resp.status_code == 404


class _FakeConsistencyStore(_Seated):
    def __init__(self, *, campaign_exists: bool = True) -> None:
        self._exists = campaign_exists

    async def get_campaign(self, campaign_id: str) -> Campaign | None:
        if not self._exists:
            return None
        return Campaign(campaign_id=campaign_id, world_id="w", branch_id="b:main")

    async def fact_consistency(self, branch_id: str) -> tuple[int, int]:
        return (3, 4)


def test_consistency_reports_the_survival_ratio() -> None:
    deps = _fake_deps()
    deps.store = _FakeConsistencyStore()  # type: ignore[assignment]
    body = TestClient(create_app(deps)).get("/campaigns/camp-1/consistency?token=tok-a").json()
    assert body == {"consistent": 3, "total": 4, "ratio": 0.75}


def test_consistency_404_for_an_unknown_campaign() -> None:
    deps = _fake_deps()
    deps.store = _FakeConsistencyStore(campaign_exists=False)  # type: ignore[assignment]
    resp = TestClient(create_app(deps)).get("/campaigns/nope/consistency?token=tok-a")
    assert resp.status_code == 404


def test_consistency_401_without_a_valid_token() -> None:
    deps = _fake_deps()
    deps.store = _FakeConsistencyStore()  # type: ignore[assignment]
    assert (
        TestClient(create_app(deps)).get("/campaigns/camp-1/consistency?token=nope").status_code
        == 401
    )


# --- BE-6 (#38): pack upload (multipart .zip) + validate — parse-only, any-authed ---

_REPO = Path(__file__).resolve().parents[3]  # tests → uro-server → packages → repo root


def _zip_dir(src: Path, *, prefix: str = "") -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        for f in sorted(src.rglob("*")):
            if f.is_file():
                zf.write(f, arcname=prefix + f.relative_to(src).as_posix())
    return buf.getvalue()


def _post_pack(deps: ServerDeps, zip_bytes: bytes, *, token: str = "tok-a") -> Any:
    return TestClient(create_app(deps)).post(
        f"/worlds/validate?token={token}",
        files={"pack": ("pack.zip", zip_bytes, "application/zip")},
    )


def test_validate_pack_grades_an_uploaded_pack() -> None:
    resp = _post_pack(_fake_deps(), _zip_dir(_REPO / "worlds" / "ashfall"))
    assert resp.status_code == 200
    body = resp.json()
    assert body["name"]  # the manifest name parsed from world.toml
    assert body["grade"] in ("runnable", "thin", "insufficient")
    assert body["counts"]["places"] > 0 and body["counts"]["actors"] > 0
    assert any(d["name"] == "geography" for d in body["dimensions"])
    assert body["ruleset_ok"] is True  # ashfall pins an installed ruleset


def test_validate_pack_handles_a_top_level_dir_in_the_zip() -> None:
    # a zip built WITH a top-level `ashfall/` dir still validates (single-subdir root detection)
    resp = _post_pack(_fake_deps(), _zip_dir(_REPO / "worlds" / "ashfall", prefix="ashfall/"))
    assert resp.status_code == 200


def test_validate_pack_400_on_a_non_zip_upload() -> None:
    assert _post_pack(_fake_deps(), b"this is not a zip").status_code == 400


def test_validate_pack_400_when_no_world_toml() -> None:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        zf.writestr("readme.txt", "hello")
    assert _post_pack(_fake_deps(), buf.getvalue()).status_code == 400


def test_validate_pack_400_on_zip_slip() -> None:
    # a malicious archive escaping the extraction dir is rejected before anything is written. The
    # pack is otherwise a good one: a rootless archive is a 400 whatever its paths are.
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        zf.writestr("world.toml", '[world]\nname = "W"\n')
        zf.writestr("../evil.txt", "pwned")
    refused = _post_pack(_fake_deps(), buf.getvalue())
    assert refused.status_code == 400 and "unsafe path" in refused.json()["detail"]
    with tempfile.TemporaryDirectory() as tmp:
        inside = Path(tmp) / "inside"
        inside.mkdir()
        with pytest.raises(HTTPException):
            _safe_extract_pack(buf.getvalue(), inside)
        assert not (Path(tmp) / "evil.txt").exists()


def test_validate_pack_401_without_a_valid_token() -> None:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        zf.writestr("world.toml", "")
    assert _post_pack(_fake_deps(), buf.getvalue(), token="nope").status_code == 401


# --- BE-9 (#41): campaign end (operator, D-44) + codex/participant memory (self-or-admin, D-39) ---


class _FakeCodexStore(_Seated):
    """EngineStore stand-in for BE-9 — end_campaign + participant memory (no live DB)."""

    def __init__(self, *, campaign_exists: bool = True, end_error: Exception | None = None) -> None:
        self._exists = campaign_exists
        self._end_error = end_error
        self.remembered: tuple[str, str, str, str | None, bool, list[str] | None] | None = None

    async def get_campaign(self, campaign_id: str) -> Campaign | None:
        return (
            Campaign(campaign_id=campaign_id, world_id="w:1", branch_id="b")
            if self._exists
            else None
        )

    async def end_campaign(
        self, campaign_id: str, marker_name: str, *, outcome: str = ""
    ) -> Marker:
        if self._end_error is not None:
            raise self._end_error
        return Marker(marker_id="m:end", world_id="w:1", name=marker_name, commit_id="c:9")

    async def participant_notes(self, participant_id: str, world_ref: str) -> list[ParticipantNote]:
        return [
            ParticipantNote(
                key="k1", text="the vault code is 4-7-1", pinned=True, entity_refs=["name:vault"]
            )
        ]

    async def participant_remember(
        self,
        participant_id: str,
        world_ref: str,
        text: str,
        *,
        key: str | None = None,
        pinned: bool = False,
        entity_refs: list[str] | None = None,
    ) -> str:
        self.remembered = (participant_id, world_ref, text, key, pinned, entity_refs)
        return key or "hash:abc"

    async def participant_forget(self, participant_id: str, world_ref: str, key: str) -> bool:
        self.forgotten = (participant_id, world_ref, key)
        return key == "k1"


def test_end_campaign_operator_marks_and_returns_the_marker() -> None:
    resp = TestClient(create_app(_operator_deps(_FakeCodexStore()))).post(
        "/campaigns/camp-1/end?token=tok-a",
        json={"marker": "campaign-a-end", "outcome": "the heir fell"},
    )
    assert resp.status_code == 200
    assert resp.json()["name"] == "campaign-a-end"


def test_end_campaign_403_for_a_plain_player_token() -> None:
    resp = TestClient(create_app(_operator_deps(_FakeCodexStore()))).post(
        "/campaigns/camp-1/end?token=tok-b", json={"marker": "x"}
    )
    assert resp.status_code == 403


def test_end_campaign_404_for_an_unknown_campaign() -> None:
    resp = TestClient(create_app(_operator_deps(_FakeCodexStore(campaign_exists=False)))).post(
        "/campaigns/nope/end?token=tok-a", json={"marker": "x"}
    )
    assert resp.status_code == 404


def test_end_campaign_400_on_a_duplicate_marker() -> None:
    store = _FakeCodexStore(end_error=ValueError("marker 'x' already exists in this world"))
    resp = TestClient(create_app(_operator_deps(store))).post(
        "/campaigns/camp-1/end?token=tok-a", json={"marker": "x"}
    )
    assert resp.status_code == 400


def test_codex_add_and_list_own_notes() -> None:
    store = _FakeCodexStore()
    client = TestClient(create_app(_operator_deps(store)))
    # player-2 (tok-b) writes their OWN codex (world-scoped, fork-surviving)
    add = client.post(
        "/campaigns/camp-1/codex?token=tok-b",
        json={"text": "the vault code is 4-7-1", "pinned": True, "refs": ["name:vault"]},
    )
    assert add.status_code == 200
    assert store.remembered == (
        "player-2",
        "w:1",
        "the vault code is 4-7-1",
        None,
        True,
        ["name:vault"],
    )
    got = client.get("/campaigns/camp-1/codex?token=tok-b").json()  # …and lists it back
    assert got["participant"] == "player-2"
    assert (
        got["notes"][0]["text"] == "the vault code is 4-7-1" and got["notes"][0]["pinned"] is True
    )


def test_codex_remove_is_your_own_note_by_its_key() -> None:
    store = _FakeCodexStore()
    client = TestClient(create_app(_operator_deps(store)))
    gone = client.delete("/campaigns/camp-1/codex/k1?token=tok-b")  # player-2's own
    assert gone.status_code == 200 and gone.json() == {"participant": "player-2", "key": "k1"}
    assert store.forgotten == ("player-2", "w:1", "k1")
    assert client.delete("/campaigns/camp-1/codex/nope?token=tok-b").status_code == 404
    # another's note is the operator's to remove, never another player's
    assert (
        client.delete("/campaigns/camp-1/codex/k1?participant=player-1&token=tok-b").status_code
        == 403
    )
    theirs = client.delete("/campaigns/camp-1/codex/k1?participant=player-2&token=tok-a")
    assert (
        theirs.status_code == 200 and theirs.json()["participant"] == "player-2"
    )  # tok-a: player-1
    assert store.forgotten == ("player-2", "w:1", "k1")
    # a key is a path segment here, so a note can't be added under one with a slash in it
    slashed = client.post("/campaigns/camp-1/codex?token=tok-b", json={"text": "x", "key": "a/b"})
    assert slashed.status_code == 400
    assert client.delete("/campaigns/camp-1/codex/k1?token=nope").status_code == 401
    missing = TestClient(create_app(_operator_deps(_FakeCodexStore(campaign_exists=False))))
    assert missing.delete("/campaigns/nope/codex/k1?token=tok-a").status_code == 404


def test_codex_403_reading_another_participants_notes_as_non_operator() -> None:
    resp = TestClient(create_app(_operator_deps(_FakeCodexStore()))).get(
        "/campaigns/camp-1/codex?token=tok-b&participant=player-1"  # tok-b is player-2, not admin
    )
    assert resp.status_code == 403


def test_codex_operator_may_read_anothers_notes() -> None:
    resp = TestClient(create_app(_operator_deps(_FakeCodexStore()))).get(
        "/campaigns/camp-1/codex?token=tok-a&participant=player-2"  # tok-a is the operator
    )
    assert resp.status_code == 200


def test_codex_401_without_a_valid_token() -> None:
    resp = TestClient(create_app(_operator_deps(_FakeCodexStore()))).get(
        "/campaigns/camp-1/codex?token=nope"
    )
    assert resp.status_code == 401


# BE-8: world export / import


def _valid_bundle(name: str = "Ashfall") -> WorldBundle:
    """A minimal, hash-chain-STAMPED bundle (one genesis commit) — verify_bundle passes as-is."""
    bundle = WorldBundle(
        world_name=name,
        commits=[
            BundleCommit(
                commit_id="c:1",
                parent_id=None,
                depth=0,
                events=[
                    BundleEvent(
                        event_id="e:1",
                        seq=0,
                        event_type="WorldGenesis",
                        world_time={},
                        caused_by={"kind": "system"},
                        payload={"world_name": name},
                    )
                ],
            )
        ],
        branches=[BundleBranch(branch_id="b:main", name="main", head_commit="c:1")],
        markers=[],
    )
    stamp_chain(bundle)
    return bundle


class _FakeExportStore:
    """EngineStore stand-in for BE-8 export/import (no live DB). `import_world` runs the REAL
    verify_bundle, so the tamper test exercises the genuine ExportError path."""

    def __init__(self, *, world_exists: bool = True) -> None:
        self._world_exists = world_exists
        self.imported: WorldBundle | None = None

    async def get_world(self, world_id: str) -> World | None:
        if not self._world_exists:
            return None
        return World(world_id=world_id, name="Ashfall", main_branch_id="b:main")

    async def export_world(self, world_id: str) -> WorldBundle:
        return _valid_bundle()

    async def import_world(self, bundle: WorldBundle) -> World:
        verify_bundle(bundle)  # ExportError on a tampered bundle — BEFORE any write
        self.imported = bundle
        return World(world_id="w:new", name=bundle.world_name, main_branch_id="b:new")


def test_export_operator_gets_a_verifiable_bundle() -> None:
    resp = TestClient(create_app(_operator_deps(_FakeExportStore()))).get(
        "/worlds/w:1/export?token=tok-a"
    )
    assert resp.status_code == 200
    body = resp.json()
    assert body["world_name"] == "Ashfall" and body["manifest_hash"]  # stamped chain present
    verify_bundle(WorldBundle.model_validate(body))  # the wire bundle round-trips + verifies


def test_export_403_for_a_plain_player_token() -> None:
    # D-45: the whole event log is omniscient disclosure → operator-only, never player-facing.
    resp = TestClient(create_app(_operator_deps(_FakeExportStore()))).get(
        "/worlds/w:1/export?token=tok-b"
    )
    assert resp.status_code == 403


def test_export_401_without_a_valid_token() -> None:
    resp = TestClient(create_app(_operator_deps(_FakeExportStore()))).get(
        "/worlds/w:1/export?token=nope"
    )
    assert resp.status_code == 401


def test_export_404_for_a_missing_world() -> None:
    resp = TestClient(create_app(_operator_deps(_FakeExportStore(world_exists=False)))).get(
        "/worlds/nope/export?token=tok-a"
    )
    assert resp.status_code == 404


def test_import_operator_instantiates_a_fresh_world() -> None:
    store = _FakeExportStore()
    resp = TestClient(create_app(_operator_deps(store))).post(
        "/worlds/import?token=tok-a", json=_valid_bundle("Emberfell").model_dump(mode="json")
    )
    assert resp.status_code == 200
    body = resp.json()
    assert body == {
        "world_id": "w:new",
        "name": "Emberfell",
        "main_branch_id": "b:new",
        # D-104: what the world says about itself (a fake store keeps none)
        "description": "",
        "tone": [],
        "content": None,
        "ruleset_id": "",  # D-115: the game it was written for
        "ruleset_config": {},
    }
    assert store.imported is not None  # the verified bundle reached the store


def test_import_403_for_a_plain_player_token() -> None:
    # D-44: import is a structural write (instantiates a world) → operator-only.
    resp = TestClient(create_app(_operator_deps(_FakeExportStore()))).post(
        "/worlds/import?token=tok-b", json=_valid_bundle().model_dump(mode="json")
    )
    assert resp.status_code == 403


def test_import_400_for_a_tampered_bundle_nothing_written() -> None:
    store = _FakeExportStore()
    bundle = _valid_bundle().model_dump(mode="json")
    bundle["world_name"] = "Tampered"  # break the manifest digest after stamping
    resp = TestClient(create_app(_operator_deps(store))).post(
        "/worlds/import?token=tok-a", json=bundle
    )
    assert resp.status_code == 400
    assert "verification failed" in resp.json()["detail"]
    assert store.imported is None  # rejected BEFORE any write


def test_import_400_for_a_malformed_bundle() -> None:
    resp = TestClient(create_app(_operator_deps(_FakeExportStore()))).post(
        "/worlds/import?token=tok-a", json={"not": "a bundle", "commits": "nope"}
    )
    assert resp.status_code == 400
    assert "malformed bundle" in resp.json()["detail"]


# BE-10: usage telemetry + world-scoped chronicle + ruleset registry


class _FakeUsageStore:
    """EngineStore stand-in for BE-10 usage + world-chronicle (no live DB)."""

    def __init__(self, *, world_exists: bool = True, branch_exists: bool = True) -> None:
        self._world_exists = world_exists
        self._branch_exists = branch_exists
        self.stage_arg: str | None = "<<unset>>"

    async def get_world(self, world_id: str) -> World | None:
        if not self._world_exists:
            return None
        return World(world_id=world_id, name="Ashfall", main_branch_id="b:main")

    async def get_branch_by_name(self, world_id: str, name: str) -> BranchInfo | None:
        if not self._branch_exists:
            return None
        return BranchInfo(
            branch_id="b:what-if", world_id=world_id, name=name, head_commit="c:9", head_depth=4
        )

    async def get_branch(self, branch_id: str) -> BranchInfo | None:
        return None

    async def days_since_last_beat(self, branch_id: str) -> int:
        return 0

    async def beat_records(self, branch_id: str, limit: int) -> list[Any]:
        from uro_core.timeline.beats import BeatCheck, BeatRecord

        return [
            BeatRecord(
                beat=BeatResolvedPayload(
                    beat_id="beat:1",
                    participant_id="player-1",
                    intent_text="strike the warlord",
                    narration="Steel meets steel under a bleeding sky.",
                ),
                commit_id="c:1",
                mode="encounter",
                checks=[
                    BeatCheck(
                        actor_id="a:pc",
                        affordance="attack",
                        outcome="success",
                        player_view={"dice": [14]},
                    )
                ],
            )
        ]

    async def usage_by_stage(
        self,
        stage: str | None = None,
        *,
        world_id: str | None = None,
        branch_ids: list[str] | None = None,
    ) -> list[dict[str, Any]]:
        self.stage_arg = stage
        return [
            {
                "stage_tag": "narrator",
                "model": None,
                "calls": 3,
                "tokens_in": 0,
                "tokens_out": 0,
                "avg_latency_ms": 12,
                "failed": 0,
            },
            {
                "stage_tag": "planner",
                "model": "gpt-x",
                "calls": 2,
                "tokens_in": 40,
                "tokens_out": 10,
                "avg_latency_ms": 30,
                "failed": 1,
            },
        ]


def test_usage_operator_gets_aggregated_stage_telemetry() -> None:
    store = _FakeUsageStore()
    resp = TestClient(create_app(_operator_deps(store))).get("/usage?token=tok-a")
    assert resp.status_code == 200
    body = resp.json()
    assert body["total_calls"] == 5 and len(body["by_stage"]) == 2  # 3 + 2
    assert store.stage_arg is None  # no ?stage= → aggregate over all


def test_usage_stage_filter_passes_through() -> None:
    store = _FakeUsageStore()
    resp = TestClient(create_app(_operator_deps(store))).get("/usage?token=tok-a&stage=planner")
    assert resp.status_code == 200 and store.stage_arg == "planner"


def test_usage_403_for_a_plain_player_token() -> None:
    # D-44: cost/model telemetry → operator-only.
    resp = TestClient(create_app(_operator_deps(_FakeUsageStore()))).get("/usage?token=tok-b")
    assert resp.status_code == 403


def test_usage_401_without_a_valid_token() -> None:
    resp = TestClient(create_app(_operator_deps(_FakeUsageStore()))).get("/usage?token=nope")
    assert resp.status_code == 401


def test_world_chronicle_operator_reads_a_named_branch() -> None:
    resp = TestClient(create_app(_operator_deps(_FakeUsageStore()))).get(
        "/worlds/w:1/chronicle?token=tok-a&branch=what-if"
    )
    assert resp.status_code == 200
    body = resp.json()
    assert body["branch"] == "what-if" and body["beats"][0]["beat_id"] == "beat:1"


def test_world_chronicle_403_for_a_plain_player_token() -> None:
    # Cross-branch narration (incl. sibling forks) → operator timeline-inspection surface.
    resp = TestClient(create_app(_operator_deps(_FakeUsageStore()))).get(
        "/worlds/w:1/chronicle?token=tok-b"
    )
    assert resp.status_code == 403


def test_world_chronicle_404_for_a_missing_world() -> None:
    resp = TestClient(create_app(_operator_deps(_FakeUsageStore(world_exists=False)))).get(
        "/worlds/nope/chronicle?token=tok-a"
    )
    assert resp.status_code == 404


def test_world_chronicle_404_for_a_missing_branch() -> None:
    resp = TestClient(create_app(_operator_deps(_FakeUsageStore(branch_exists=False)))).get(
        "/worlds/w:1/chronicle?token=tok-a&branch=ghost"
    )
    assert resp.status_code == 404


def test_world_chronicle_400_for_a_non_integer_limit() -> None:
    resp = TestClient(create_app(_operator_deps(_FakeUsageStore()))).get(
        "/worlds/w:1/chronicle?token=tok-a&limit=abc"
    )
    assert resp.status_code == 400


def _rulesets_deps(rulesets: object) -> ServerDeps:
    deps = _fake_deps()
    deps.is_admin = lambda t: t == "tok-a"
    deps.list_rulesets = rulesets  # type: ignore[assignment]
    return deps


def test_rulesets_any_authed_lists_the_registry() -> None:
    canned = [{"id": "uro-basic", "version": "0", "sheet_schema": {"hp": "int"}}]
    resp = TestClient(create_app(_rulesets_deps(lambda: canned))).get("/rulesets?token=tok-b")
    assert resp.status_code == 200  # a plain player token is fine — public capability info
    assert resp.json()["rulesets"] == canned


def test_rulesets_reflects_the_real_registry() -> None:
    # Wire the REAL composition closure: the two built-ins, each with id@version + sheet shape.
    from uro_core.rulesets import registry as ruleset_registry

    def real() -> list[dict[str, Any]]:
        return [
            {
                "id": ruleset_registry.resolve(rid).id,
                "version": ruleset_registry.resolve(rid).version,
                "sheet_schema": ruleset_registry.resolve(rid).sheet_schema(),
            }
            for rid in ruleset_registry.available()
        ]

    resp = TestClient(create_app(_rulesets_deps(real))).get("/rulesets?token=tok-a")
    assert resp.status_code == 200
    ids = {r["id"] for r in resp.json()["rulesets"]}
    assert {"uro-basic", "uro-pbta"} <= ids


def test_rulesets_501_when_not_wired() -> None:
    resp = TestClient(create_app(_rulesets_deps(None))).get("/rulesets?token=tok-a")
    assert resp.status_code == 501


def test_rulesets_401_without_a_valid_token() -> None:
    resp = TestClient(create_app(_rulesets_deps(lambda: []))).get("/rulesets?token=nope")
    assert resp.status_code == 401


# BE-7 (#39): AI world-authoring stages (backfill + probe) over HTTP — operator-only, stub-tested


async def _fake_backfill(pack: Any) -> Any:
    """A canned backfill closure (no live model): append one ai_backfill conflict seed."""
    from uro_core.worldpack.models import ThreadSeed

    seed = ThreadSeed(
        id="t:ai",
        stakes="a rival house covets the throne",
        state="offered",
        provenance="ai_backfill",
    )
    added = [f"conflict seed (ai_backfill): {seed.stakes}"]
    return pack.model_copy(update={"threads": [*pack.threads, seed]}), added


async def _fake_probe(manifest: Any, tries: int) -> Any:
    """A canned probe report (no live model). Echoes `tries` into the detail for passthrough."""
    from uro_core.engines.probe import ProbeReport, ProbeResult

    return ProbeReport(
        world=manifest.name,
        results=[
            ProbeResult(name="structured_output", status="pass", detail=f"{tries}/{tries} valid"),
            ProbeResult(name="content_rating", status="warn", detail="model softened a category"),
        ],
    )


def _authoring_deps() -> ServerDeps:
    """Operator (tok-a) deps with backfill+probe wired to canned closures (no live LLM)."""
    deps = _fake_deps()
    deps.is_admin = lambda t: t == "tok-a"
    deps.backfill = _fake_backfill  # type: ignore[assignment]
    deps.probe = _fake_probe  # type: ignore[assignment]
    return deps


def _post_authoring(deps: ServerDeps, path: str, *, token: str = "tok-a") -> Any:
    return TestClient(create_app(deps)).post(
        f"{path}?token={token}",
        files={"pack": ("pack.zip", _zip_dir(_REPO / "worlds" / "thornwood"), "application/zip")},
    )


# --- backfill ---


def test_backfill_operator_previews_ai_seeds() -> None:
    resp = _post_authoring(_authoring_deps(), "/worlds/backfill")
    assert resp.status_code == 200
    body = resp.json()
    assert body["added"] and body["before_grade"] and body["after_grade"]
    # only the ai_backfill seed is surfaced (preview — nothing committed)
    assert [s["provenance"] for s in body["seeds"]] == ["ai_backfill"]


def test_backfill_names_the_unnamed_and_runs_only_what_is_asked(tmp_path: Path) -> None:
    # D-129: a seed with an empty name comes back named (id to name), and `?only=` is passed on.
    pack = tmp_path / "pack"
    (pack / "entities").mkdir(parents=True)
    (pack / "world.toml").write_text('[world]\nname = "Unnamed"\n')
    (pack / "entities" / "places.yaml").write_text(
        '- {id: r1, name: "", kind: region}\n- {id: s1, name: "Oldgate", kind: settlement}\n'
    )
    seen: list[Any] = []

    async def naming(parsed: Any, only: Any = None) -> Any:
        seen.append(only)
        name = "The Karhold Peaks"
        places = [p.model_copy(update={"name": p.name or name}) for p in parsed.places]
        return parsed.model_copy(update={"places": places}), [f"name (place r1): {name}"]

    deps = _authoring_deps()
    deps.backfill = naming  # type: ignore[assignment]
    client = TestClient(create_app(deps))
    files = {"pack": ("pack.zip", _zip_dir(pack), "application/zip")}
    resp = client.post("/worlds/backfill?token=tok-a&only=names", files=files)
    assert resp.status_code == 200, resp.text
    assert resp.json()["names"] == {"r1": "The Karhold Peaks"}  # the one that had no name
    assert seen == [frozenset({"names"})]
    assert client.post("/worlds/backfill?token=tok-a&only=sorcery", files=files).status_code == 400
    # a backfill that takes no filter (an embedder's) says so instead of ignoring it
    deps.backfill = _fake_backfill  # type: ignore[assignment]
    assert client.post("/worlds/backfill?token=tok-a&only=names", files=files).status_code == 501
    assert client.post("/worlds/backfill?token=tok-a", files=files).json()["names"] == {}


def test_backfill_403_for_a_plain_player_token() -> None:
    # D-44: a live, uncapped LLM call → operator-only (cost).
    assert _post_authoring(_authoring_deps(), "/worlds/backfill", token="tok-b").status_code == 403


def test_backfill_401_without_a_valid_token() -> None:
    assert _post_authoring(_authoring_deps(), "/worlds/backfill", token="nope").status_code == 401


def test_backfill_501_when_no_provider_wired() -> None:
    deps = _fake_deps()
    deps.is_admin = lambda t: t == "tok-a"  # operator, but deps.backfill stays None
    assert _post_authoring(deps, "/worlds/backfill").status_code == 501


def test_backfill_502_on_a_provider_error() -> None:
    from uro_core.errors import ProviderError

    async def _boom(pack: Any) -> Any:
        raise ProviderError("model unreachable")

    deps = _authoring_deps()
    deps.backfill = _boom  # type: ignore[assignment]
    resp = _post_authoring(deps, "/worlds/backfill")
    assert resp.status_code == 502 and "provider error" in resp.json()["detail"]


def test_backfill_400_on_a_non_zip_upload() -> None:
    resp = TestClient(create_app(_authoring_deps())).post(
        "/worlds/backfill?token=tok-a",
        files={"pack": ("pack.zip", b"not a zip", "application/zip")},
    )
    assert resp.status_code == 400


# --- probe ---


def test_probe_operator_gets_a_warn_not_fail_report() -> None:
    resp = TestClient(create_app(_authoring_deps())).post(
        "/worlds/probe?token=tok-a&tries=5",
        files={"pack": ("pack.zip", _zip_dir(_REPO / "worlds" / "thornwood"), "application/zip")},
    )
    assert resp.status_code == 200
    body = resp.json()
    assert body["ok"] is True  # a 'warn' is not a 'fail' → report.ok stays True
    assert any("softened" in w for w in body["warnings"])
    assert body["results"][0]["detail"] == "5/5 valid"  # tries passed through


def test_probe_403_for_a_plain_player_token() -> None:
    assert _post_authoring(_authoring_deps(), "/worlds/probe", token="tok-b").status_code == 403


def test_probe_501_when_no_provider_wired() -> None:
    deps = _fake_deps()
    deps.is_admin = lambda t: t == "tok-a"
    assert _post_authoring(deps, "/worlds/probe").status_code == 501


def test_probe_400_on_a_bad_or_out_of_range_tries() -> None:
    client = TestClient(create_app(_authoring_deps()))
    z = {"pack": ("pack.zip", _zip_dir(_REPO / "worlds" / "thornwood"), "application/zip")}
    assert client.post("/worlds/probe?token=tok-a&tries=abc", files=z).status_code == 400
    assert client.post("/worlds/probe?token=tok-a&tries=99", files=z).status_code == 400


def test_probe_reports_a_failing_model_as_200_not_an_error() -> None:
    # warn-not-fail (D-24): even an all-fail report is a 200 with ok=False, never a 4xx/5xx.
    async def _all_fail(manifest: Any, tries: int) -> Any:
        from uro_core.engines.probe import ProbeReport, ProbeResult

        return ProbeReport(
            world=manifest.name,
            results=[ProbeResult(name="structured_output", status="fail", detail="0/3 valid")],
        )

    deps = _authoring_deps()
    deps.probe = _all_fail  # type: ignore[assignment]
    resp = _post_authoring(deps, "/worlds/probe")
    assert resp.status_code == 200 and resp.json()["ok"] is False


def test_probe_502_on_a_provider_error() -> None:
    from uro_core.errors import ProviderError

    async def _boom(manifest: Any, tries: int) -> Any:
        raise ProviderError("judge model unreachable")

    deps = _authoring_deps()
    deps.probe = _boom  # type: ignore[assignment]
    assert _post_authoring(deps, "/worlds/probe").status_code == 502


def test_pack_upload_rejects_oversized_body_before_parsing(monkeypatch: Any) -> None:
    # BE-7 hardening: an over-cap multipart upload to a pack route is 413'd by Content-Length
    # BEFORE the body is spooled — so a large body can't be buffered pre-auth. Even a NO-token
    # request is rejected (the guard runs ahead of auth). Small cap keeps the test fast.
    monkeypatch.setattr("uro_server.app._MAX_PACK_BYTES", 100)
    big = {"pack": ("big.zip", b"0" * 500, "application/zip")}
    client = TestClient(create_app(_authoring_deps()))
    for path in ("/worlds/backfill", "/worlds/probe", "/worlds/validate"):
        assert (
            client.post(f"{path}?token=nope", files=big).status_code == 413
        )  # no token, still 413
    # /worlds/import (a JSON bundle) is NOT capped by this guard — a large world must import.
    assert (
        "/worlds/import"
        not in __import__("uro_server.app", fromlist=["_PACK_UPLOAD_PATHS"])._PACK_UPLOAD_PATHS
    )


# BE-11 (#43): the WS wire contract — docs/08 now agrees frame-for-frame with app.py.
# These assert the EXACT shape (key set) of each real frame + that undocumented client frames
# are ignored. (vote_*/proposal_opened/not_your_turn/table_talk/beat_failed are shape-checked in
# the arbiter tests above.)


def test_ws_intent_beat_frame_shapes() -> None:
    client = TestClient(create_app(_fake_deps()))
    with client.websocket_connect("/campaigns/camp-1/play?token=tok-a") as ws:
        assert set(_recv_until(ws, "participant_joined")[-1]) == {"type", "participant_id"}
        ws.send_json({"type": "intent", "text": "I scan the pier"})
        msgs = _recv_until(ws, "beat_committed")
    started = next(m for m in msgs if m["type"] == "beat_started")
    chunk = next(m for m in msgs if m["type"] == "narration_chunk")
    committed = next(m for m in msgs if m["type"] == "beat_committed")
    assert set(started) == {"type", "participant_id", "intent"}
    assert set(chunk) == {"type", "participant_id", "text"}
    assert set(committed) == {"type", "participant_id", "intent", "narration", "commit_id"}
    # No universal envelope: real frames carry NO campaign_id / beat_id (docs/08 BE-11 retraction).
    assert all("campaign_id" not in m and "beat_id" not in m for m in msgs)


def test_ws_unknown_client_frames_are_ignored() -> None:
    # encounter_action / pin_actor are documented as future GROWs, NOT handled today — sending them
    # must be a silent no-op (no beat, no echo), and the loop must keep serving the next intent.
    client = TestClient(create_app(_fake_deps()))
    with client.websocket_connect("/campaigns/camp-1/play?token=tok-a") as ws:
        _recv_until(ws, "participant_joined")
        ws.send_json({"type": "encounter_action", "action": "swing"})
        ws.send_json({"type": "pin_actor", "actor_id": "a:hero"})
        ws.send_json(
            {"type": "intent", "text": "I press on"}
        )  # still served after the ignored ones
        msgs = _recv_until(ws, "beat_committed")
    assert not any(m["type"] in ("encounter_action", "pin_actor") for m in msgs)  # never echoed


def test_ws_intent_rejected_frame_shape() -> None:
    from uro_core.session import AdmitDecision, SoloArbiter

    class _RejectArbiter(SoloArbiter):
        async def admit(self, campaign_id: str, participant_id: str, intent: str) -> AdmitDecision:
            return AdmitDecision.REJECTED

    client = TestClient(create_app(_fake_deps(), arbiter=_RejectArbiter()))
    with client.websocket_connect("/campaigns/camp-1/play?token=tok-a") as ws:
        _recv_until(ws, "participant_joined")
        ws.send_json({"type": "intent", "text": "I do the forbidden thing"})
        rejected = _recv_until(ws, "intent_rejected")[-1]
    assert set(rejected) == {"type", "participant_id", "text"}
    assert rejected["participant_id"] == "player-1" and rejected["text"]


def test_ws_modifiers_ride_an_operators_intent_and_no_one_elses() -> None:
    # D-130: modifiers move dice, so only an operator's connection may send them; a player's, or a
    # malformed one, refuses the turn with the reason, and nothing is run without them.
    got: list[Any] = []

    async def run_beat(  # type: ignore[no-untyped-def]
        campaign_id: str, participant: str, text: str, action=None, modifiers=None
    ):
        got.append(modifiers)
        yield "Done."

    deps = _fake_deps()
    deps.run_beat = run_beat  # type: ignore[assignment]
    deps.is_admin = lambda t: t == "tok-a"
    client = TestClient(create_app(deps))
    with client.websocket_connect("/campaigns/camp-1/play?token=tok-a") as ws:
        _recv_until(ws, "participant_joined")
        ws.send_json({"type": "intent", "text": "I climb", "modifiers": {"tired": True}})
        _recv_until(ws, "beat_committed")
        ws.send_json({"type": "intent", "text": "I climb", "id": "x1", "modifiers": ["tired"]})
        bad = _recv_until(ws, "intent_rejected")[-1]
        ws.send_json({"type": "intent", "text": "I rest"})
        _recv_until(ws, "beat_committed")
    assert bad["reason"] == "modifiers must be an object" and bad["intent_id"] == "x1"
    assert got == [{"tired": True}, None]  # the refused turn ran nothing
    with client.websocket_connect("/campaigns/camp-1/play?token=tok-b") as ws:
        _recv_until(ws, "participant_joined")
        ws.send_json({"type": "intent", "text": "I win", "modifiers": {"advantage": True}})
        refused = _recv_until(ws, "intent_rejected")[-1]
    assert refused["reason"] == "modifiers are an operator's to send"
    assert got == [{"tired": True}, None]


def test_ws_outcome_recorded_broadcast_shape() -> None:
    # The Chronicler outcome endpoint broadcasts an `outcome_recorded` frame to the play channel —
    # a real server→client frame docs/08 previously omitted (BE-11). Assert it reaches a listener.
    async def report_outcome(campaign_id: str, bundle: dict[str, Any]) -> dict[str, Any]:
        return {"committed_events": 2, "commit_id": "c:xyz", "receipt": []}

    deps = _fake_deps()
    deps.report_outcome = report_outcome
    deps.is_admin = lambda t: t == "tok-a"
    client = TestClient(create_app(deps))
    with client.websocket_connect("/campaigns/camp-1/play?token=tok-a") as ws:
        _recv_until(ws, "participant_joined")
        resp = client.post(
            "/campaigns/camp-1/encounters/e:battle-9/outcome?token=tok-a", json={"feats": []}
        )
        assert resp.status_code == 200
        frame = _recv_until(ws, "outcome_recorded")[-1]
    assert frame["encounter_id"] == "e:battle-9"
    assert frame["committed_events"] == 2 and frame["commit_id"] == "c:xyz"


# Holistic-review fixes: transport-level (zip-bomb decompressed cap, dry-run campaign-scope)


def test_pack_upload_rejects_a_zip_bomb_by_decompressed_size(monkeypatch: Any) -> None:
    # A tiny archive whose DECOMPRESSED bytes exceed the cap is 413'd mid-extraction — the
    # compressed-byte cap + Content-Length middleware don't bound this (holistic review).
    monkeypatch.setattr("uro_server.app._MAX_UNCOMPRESSED_BYTES", 100)
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("world.toml", b"x" * 5000)  # 5 KB decompressed > 100-byte cap
    resp = TestClient(create_app(_authoring_deps())).post(
        "/worlds/validate?token=tok-a",
        files={"pack": ("pack.zip", buf.getvalue(), "application/zip")},
    )
    assert resp.status_code == 413


def test_dry_run_rejects_a_foreign_scoped_token() -> None:
    # A minted token scoped to camp-1 can't dry-run camp-2 (LLM cost + state read) — review fix.
    async def _preview(campaign_id: str, participant: str, intent: str) -> list[dict[str, Any]]:
        return []

    deps = _fake_deps()
    deps.preview_beat = _preview
    deps.token_campaign = lambda t: "camp-1" if t == "tok-a" else None  # tok-a minted for camp-1
    client = TestClient(create_app(deps))
    blocked = client.post("/campaigns/camp-2/dry-run?token=tok-a", json={"intent": "x"})
    assert blocked.status_code == 403
    own = client.post("/campaigns/camp-1/dry-run?token=tok-a", json={"intent": "x"})
    assert own.status_code == 200  # …but tok-a works on its OWN campaign


def test_cors_disabled_by_default() -> None:
    # No --cors-origin → no CORS header, so a browser SPA on another origin is blocked (the symptom
    # that surfaced this: a console on :5173 → uro-server on :8000 showed all-red network calls).
    client = TestClient(create_app(_fake_deps()))
    resp = client.get("/healthz", headers={"Origin": "http://localhost:5173"})
    assert resp.status_code == 200
    assert "access-control-allow-origin" not in resp.headers


def test_cors_allows_a_configured_origin() -> None:
    # An allowed origin gets echoed back (simple request) and cleared by preflight (OPTIONS).
    origin = "http://localhost:5173"
    client = TestClient(create_app(_fake_deps(), cors_origins=[origin]))
    simple = client.get("/healthz", headers={"Origin": origin})
    assert simple.headers.get("access-control-allow-origin") == origin

    preflight = client.options(
        "/campaigns/camp-1/dry-run",
        headers={
            "Origin": origin,
            "Access-Control-Request-Method": "POST",
            "Access-Control-Request-Headers": "authorization",
        },
    )
    assert preflight.status_code == 200
    assert preflight.headers.get("access-control-allow-origin") == origin
    # Bearer tokens ride the Authorization header — the preflight must green-light it.
    assert "authorization" in preflight.headers.get("access-control-allow-headers", "").lower()


def test_cors_wildcard_drops_credentials() -> None:
    # '*' is dev-only allow-any; per the CORS spec a wildcard origin cannot carry credentials, so
    # the middleware must NOT also assert allow-credentials (browsers reject that combination).
    client = TestClient(create_app(_fake_deps(), cors_origins=["*"]))
    resp = client.get("/healthz", headers={"Origin": "http://anything.example"})
    assert resp.headers.get("access-control-allow-origin") == "*"
    assert "access-control-allow-credentials" not in resp.headers


# --- Model-connection registry over HTTP (D-47, docs/20 — slice 2; operator-only) ---------------


class _FakeRegistryStore:
    """In-memory ModelRegistry stand-in for the /providers endpoint tests (no DB, no real crypto —
    the encryption itself is covered in uro-core). `no_kek=True` makes add_credential raise, to
    exercise the 501-when-unconfigured path."""

    def __init__(self, *, no_kek: bool = False) -> None:
        self._conns: dict[str, ModelConnection] = {}
        self._creds: dict[str, ProviderCredential] = {}
        self._roles: dict[str, RoleBinding] = {}
        self._no_kek = no_kek
        self._n = 0

    def _id(self, prefix: str) -> str:
        self._n += 1
        return f"{prefix}-{self._n}"

    async def add_connection(self, *, name, provider, base_url=None, auth_id=None):  # type: ignore[no-untyped-def]
        cid = self._id("conn")
        self._conns[cid] = ModelConnection(
            id=cid, name=name, provider=provider, base_url=base_url, auth_id=auth_id
        )
        return cid

    async def list_connections(self):  # type: ignore[no-untyped-def]
        return list(self._conns.values())

    async def get_connection(self, connection_id):  # type: ignore[no-untyped-def]
        return self._conns.get(connection_id)

    async def set_connection_enabled(self, connection_id, enabled):  # type: ignore[no-untyped-def]
        c = self._conns.get(connection_id)
        if c is None:
            return False
        self._conns[connection_id] = c.model_copy(update={"is_enabled": enabled})
        return True

    async def set_connection_models(self, connection_id, models):  # type: ignore[no-untyped-def]
        c = self._conns.get(connection_id)
        if c is None:
            return False
        self._conns[connection_id] = c.model_copy(update={"cached_models": models})
        return True

    async def get_extraction_policy(self):  # type: ignore[no-untyped-def]
        from uro_core.domain.extraction_policy import ExtractionPolicy

        return getattr(self, "_policy", None) or ExtractionPolicy()

    async def set_extraction_policy(self, policy):  # type: ignore[no-untyped-def]
        self._policy = policy

    async def delete_connection(self, connection_id):  # type: ignore[no-untyped-def]
        existed = self._conns.pop(connection_id, None) is not None
        for role in [r for r, b in self._roles.items() if b.connection_id == connection_id]:
            del self._roles[role]  # cascade
        return existed

    async def add_credential(
        self, *, provider, access_token, refresh_token=None, auth_mode="api_key"
    ):  # type: ignore[no-untyped-def]
        if self._no_kek:
            raise SecretsUnavailable("URO_SECRET_KEY is not set")
        clean_secret(access_token)  # mirror the real store: reject an embedded CR/LF → ValueError
        cid = self._id("cred")
        self._creds[cid] = ProviderCredential(
            id=cid,
            provider=provider,
            auth_mode=auth_mode,
            has_access_token=access_token is not None,
            has_refresh_token=refresh_token is not None,
        )
        return cid

    async def list_credentials(self):  # type: ignore[no-untyped-def]
        return list(self._creds.values())

    async def delete_credential(self, credential_id):  # type: ignore[no-untyped-def]
        existed = self._creds.pop(credential_id, None) is not None
        for cid, c in self._conns.items():
            if c.auth_id == credential_id:
                self._conns[cid] = c.model_copy(update={"auth_id": None})  # ON DELETE SET NULL
        return existed

    async def set_role_binding(self, role, connection_id, model, *, reasoning_effort=None):  # type: ignore[no-untyped-def]
        self._roles[role] = RoleBinding(
            role=role, connection_id=connection_id, model=model, reasoning_effort=reasoning_effort
        )

    async def list_role_bindings(self):  # type: ignore[no-untyped-def]
        return list(self._roles.values())

    async def delete_role_binding(self, role):  # type: ignore[no-untyped-def]
        return self._roles.pop(role, None) is not None


def _reg_client(store: object = None) -> TestClient:
    deps = _fake_deps()
    deps.store = store or _FakeRegistryStore()  # type: ignore[assignment]
    deps.is_admin = lambda t: t == "tok-a"  # tok-a operator, tok-b player
    return TestClient(create_app(deps))


def test_providers_crud_roundtrip_operator() -> None:
    client = _reg_client()
    cred_id = client.post(
        "/providers/credentials?token=tok-a",
        json={"provider": "openai", "access_token": "sk-super-secret"},
    ).json()["id"]
    conn_id = client.post(
        "/providers?token=tok-a",
        json={"name": "oai", "provider": "openai", "auth_id": cred_id},
    ).json()["id"]
    assert (
        client.put(
            "/providers/roles/narrator?token=tok-a",
            json={"connection_id": conn_id, "model": "gpt-4o"},
        ).status_code
        == 200
    )

    snap = client.get("/providers?token=tok-a")
    body = snap.json()
    assert any(c["id"] == conn_id for c in body["connections"])
    assert any(c["id"] == cred_id and c["has_access_token"] for c in body["credentials"])
    assert body["roles"][0]["role"] == "narrator"
    assert "sk-super-secret" not in snap.text  # the secret NEVER leaves the server

    assert client.patch(f"/providers/{conn_id}?token=tok-a", json={"is_enabled": False}).json()[
        "updated"
    ]
    assert client.delete("/providers/roles/narrator?token=tok-a").json()["deleted"]
    assert client.delete(f"/providers/{conn_id}?token=tok-a").json()["deleted"]
    assert client.delete(f"/providers/credentials/{cred_id}?token=tok-a").json()["deleted"]


def test_a_cli_connection_must_name_its_cli() -> None:
    # Review (D-72): a claude_cli/codex_cli base_url is an executable to run, so it may only name
    # that CLI — not /bin/sh or any other program.
    client = _reg_client()
    bad = {"name": "c", "provider": "claude_cli", "base_url": "/bin/sh"}
    resp = client.post("/providers?token=tok-a", json=bad)
    assert resp.status_code == 400 and "claude" in resp.json()["detail"]
    good = {"name": "c", "provider": "claude_cli", "base_url": "/opt/homebrew/bin/claude"}
    assert client.post("/providers?token=tok-a", json=good).status_code == 200


def test_providers_are_operator_only() -> None:
    client = _reg_client()
    cases = [
        ("get", "/providers", None),
        ("post", "/providers", {"name": "x", "provider": "stub"}),
        ("post", "/providers/credentials", {"provider": "openai", "access_token": "sk"}),
        ("put", "/providers/roles/narrator", {"connection_id": "c", "model": "m"}),
        ("delete", "/providers/roles/narrator", None),
    ]
    for method, path, payload in cases:
        assert client.request(method, f"{path}?token=tok-b", json=payload).status_code == 403, (
            f"{method} {path} should be operator-only (player→403)"
        )
        assert client.request(method, path, json=payload).status_code == 401, f"{method} {path}"


def test_bind_validates_role_and_connection() -> None:
    client = _reg_client()
    assert (
        client.put(
            "/providers/roles/bogus?token=tok-a", json={"connection_id": "c", "model": "m"}
        ).status_code
        == 400
    )  # unknown role
    assert (
        client.put(
            "/providers/roles/narrator?token=tok-a",
            json={"connection_id": "ghost", "model": "m"},
        ).status_code
        == 400
    )  # unknown connection


def test_create_credential_501_without_a_kek() -> None:
    client = _reg_client(store=_FakeRegistryStore(no_kek=True))
    resp = client.post(
        "/providers/credentials?token=tok-a", json={"provider": "openai", "access_token": "sk"}
    )
    assert resp.status_code == 501  # credential storage disabled (no URO_SECRET_KEY)


# --- slice 3/4: embedder validation + refresh/test/reload endpoints ------------------------------


def test_embedder_role_requires_an_embedding_model() -> None:
    client = _reg_client()
    cid = client.post("/providers?token=tok-a", json={"name": "oai", "provider": "openai"}).json()[
        "id"
    ]
    # embedder ← a CHAT model → 400 (slice 3 modality validation)
    bad = client.put(
        "/providers/roles/embedder?token=tok-a", json={"connection_id": cid, "model": "gpt-4o"}
    )
    assert bad.status_code == 400
    # embedder ← an embedding model → ok
    ok = client.put(
        "/providers/roles/embedder?token=tok-a",
        json={"connection_id": cid, "model": "text-embedding-3-small"},
    )
    assert ok.status_code == 200
    # a non-embedder role accepts a chat model fine
    assert (
        client.put(
            "/providers/roles/narrator?token=tok-a",
            json={"connection_id": cid, "model": "gpt-4o"},
        ).status_code
        == 200
    )


def test_default_probe_model_skips_the_sorted_discovery_head() -> None:
    # The connection-level test canary must NOT be cached_models[0]: discovery returns a SORTED
    # list, so OpenAI's leads with the legacy `babbage-002` the chat-probe can't call (the bug).
    from uro_core.ports.model_registry import ModelConnection
    from uro_core.providers.registry import default_probe_model as _default_probe_model

    oai = ModelConnection(
        id="c1",
        name="oai",
        provider="openai",
        cached_models=[{"id": "babbage-002"}, {"id": "gpt-4o"}],
    )
    assert _default_probe_model(oai) == "gpt-4o-mini"  # the known-good default, not babbage-002
    # local/openai_compat have no reliable pinned chat model → probe their OWN first discovered one
    loc = ModelConnection(
        id="c2", name="ollama", provider="local", cached_models=[{"id": "llama3.2"}]
    )
    assert _default_probe_model(loc) == "llama3.2"
    compat = ModelConnection(
        id="c3",
        name="vllm",
        provider="openai_compat",
        base_url="http://x/v1",
        cached_models=[{"id": "mixtral"}],
    )
    assert _default_probe_model(compat) == "mixtral"
    # local with nothing discovered yet → the pinned llama3.1 fallback (better than an empty probe)
    assert _default_probe_model(ModelConnection(id="c4", name="ll", provider="local")) == "llama3.1"


def _reg_client_with_ops() -> TestClient:
    deps = _fake_deps()
    deps.store = _FakeRegistryStore()  # type: ignore[assignment]
    deps.is_admin = lambda t: t == "tok-a"

    async def _refresh(cid: str) -> list[dict[str, str]]:
        return [{"id": "gpt-4o", "modality": "chat"}]

    async def _test(cid: str, model: str, effort: str | None = None) -> dict[str, object]:
        return {"ok": True, "detail": "pong"}

    async def _reload() -> dict[str, object]:
        return {"reloaded": True}

    deps.refresh_models = _refresh  # type: ignore[assignment]
    deps.test_connection = _test  # type: ignore[assignment]
    deps.reload_router = _reload  # type: ignore[assignment]
    return TestClient(create_app(deps))


def test_refresh_test_reload_happy_path_and_operator_only() -> None:
    client = _reg_client_with_ops()
    assert (
        client.post("/providers/conn_1/refresh?token=tok-a").json()["models"][0]["id"] == "gpt-4o"
    )
    assert client.post("/providers/conn_1/test?token=tok-a", json={"model": "gpt-4o"}).json()["ok"]
    assert client.post("/providers/reload?token=tok-a").json()["reloaded"] is True
    # operator-only (a player token → 403)
    assert client.post("/providers/conn_1/refresh?token=tok-b").status_code == 403
    assert client.post("/providers/conn_1/test?token=tok-b", json={}).status_code == 403
    assert client.post("/providers/reload?token=tok-b").status_code == 403


def test_refresh_501_when_discovery_unwired() -> None:
    # _reg_client leaves refresh_models=None (transport-only deployment) → 501, not a 500.
    client = _reg_client()
    assert client.post("/providers/conn_1/refresh?token=tok-a").status_code == 501
    assert client.post("/providers/reload?token=tok-a").status_code == 501


# --- holistic-review hardening: credential 400 + empty-model 400 ---------------------------------


def test_create_credential_rejects_a_control_char_key() -> None:
    # An embedded CR/LF in the key → 400 at ingestion (root-cause fix for the leak), not a 500.
    client = _reg_client()
    resp = client.post(
        "/providers/credentials?token=tok-a",
        json={"provider": "openai", "access_token": "sk-leak\nmore"},
    )
    assert resp.status_code == 400


def test_set_role_rejects_an_empty_model() -> None:
    client = _reg_client()
    cid = client.post("/providers?token=tok-a", json={"name": "s", "provider": "stub"}).json()["id"]
    resp = client.put(
        "/providers/roles/narrator?token=tok-a", json={"connection_id": cid, "model": "  "}
    )
    assert resp.status_code == 400


# --- codex (ChatGPT-subscription) OAuth device flow (D-47 slice 2) -------------------------------


def test_codex_pending_store_put_get_pop_and_expiry() -> None:
    import time

    from uro_server.app import _CodexPendingStore

    s = _CodexPendingStore()
    lid = s.put({"device_auth_id": "d", "user_code": "u", "expires_at": time.time() + 100})
    got = s.get(lid)
    assert got is not None and got["device_auth_id"] == "d"
    s.pop(lid)
    assert s.get(lid) is None
    expired = s.put({"expires_at": time.time() - 1})  # already past → pruned on read
    assert s.get(expired) is None


def test_codex_endpoints_are_operator_only_and_501_when_unwired() -> None:
    client = _reg_client()  # _fake_deps leaves codex_start/codex_poll = None
    # operator (tok-a) but unwired → 501
    assert client.post("/providers/codex/start?token=tok-a", json={}).status_code == 501
    assert (
        client.post("/providers/codex/poll?token=tok-a", json={"login_id": "x"}).status_code == 501
    )
    # a player token (tok-b) → 403 before the 501 (the operator gate fires first)
    assert client.post("/providers/codex/start?token=tok-b", json={}).status_code == 403
    assert (
        client.post("/providers/codex/poll?token=tok-b", json={"login_id": "x"}).status_code == 403
    )


def _codex_client() -> TestClient:
    """A client whose codex_start/codex_poll are the REAL engine_deps closures over a fake store."""
    from uro_core.pipeline.engine import Engine
    from uro_core.providers.adapters.stub import StubProvider
    from uro_core.providers.router import ProviderRouter
    from uro_core.rulesets.uro_basic import UroBasic
    from uro_server.app import engine_deps

    store = _FakeRegistryStore()
    engine = Engine(store, ProviderRouter(bindings={}, default=StubProvider()), ruleset=UroBasic())
    deps = engine_deps(store, engine, {"tok-a": "op"}, admin_tokens={"tok-a"})  # type: ignore[arg-type]
    return TestClient(create_app(deps))


def test_codex_login_flow_creates_a_connection(monkeypatch) -> None:  # type: ignore[no-untyped-def]
    from uro_core.providers import codex_auth

    client = _codex_client()

    async def fake_device_code(**kw: object) -> dict[str, object]:
        return {
            "device_auth_id": "dev1",
            "user_code": "J7DE-8NXJS",
            "verification_uri": "https://auth.openai.com/codex/device",
            "interval": 5,
            "expires_in": 900,
        }

    monkeypatch.setattr(codex_auth, "request_device_code", fake_device_code)
    start = client.post("/providers/codex/start?token=tok-a", json={"name": "my-codex"})
    assert start.status_code == 200
    body = start.json()
    assert body["user_code"] == "J7DE-8NXJS"
    login_id = body["login_id"]

    # a missing login_id is a 400
    assert client.post("/providers/codex/poll?token=tok-a", json={}).status_code == 400

    # first poll: the user hasn't approved yet → pending
    async def poll_pending(dev: str, code: str, **kw: object) -> None:
        return None

    monkeypatch.setattr(codex_auth, "poll_device_auth", poll_pending)
    assert client.post("/providers/codex/poll?token=tok-a", json={"login_id": login_id}).json() == {
        "status": "pending"
    }

    # second poll: approved → exchange + discover → a codex connection is created
    async def poll_done(dev: str, code: str, **kw: object) -> dict[str, str]:
        return {"authorization_code": "AC", "code_verifier": "V"}

    async def fake_exchange(code: str, verifier: str, **kw: object) -> dict[str, str]:
        return {"access_token": "AT", "refresh_token": "RT"}

    async def fake_discover(token: str, **kw: object) -> list[dict[str, str]]:
        return [{"id": "gpt-5-codex", "modality": "chat"}]

    monkeypatch.setattr(codex_auth, "poll_device_auth", poll_done)
    monkeypatch.setattr(codex_auth, "exchange_code", fake_exchange)
    monkeypatch.setattr(codex_auth, "discover_codex_models", fake_discover)
    done = client.post("/providers/codex/poll?token=tok-a", json={"login_id": login_id}).json()
    assert done["status"] == "connected"
    assert done["models"] == [{"id": "gpt-5-codex", "modality": "chat"}]

    # the connection now exists: a codex kind, named, linked to a credential
    conns = client.get("/providers?token=tok-a").json()["connections"]
    assert len(conns) == 1
    assert conns[0]["provider"] == "codex"
    assert conns[0]["name"] == "my-codex"
    assert conns[0]["auth_id"]

    # the login is consumed → a further poll is a 404
    assert (
        client.post("/providers/codex/poll?token=tok-a", json={"login_id": login_id}).status_code
        == 404
    )


# --- extraction policy (D-49) --------------------------------------------------------------------


def test_extraction_policy_get_patch_and_operator_only() -> None:
    client = _reg_client()  # tok-a operator, tok-b player
    assert client.get("/extraction-policy?token=tok-a").json() == {
        "extract_actors": True,
        "extract_places": True,
        "extract_factions": True,
        "extract_threads": True,
        "extract_claims": True,
    }
    # PATCH a subset — the rest are preserved
    patched = client.patch("/extraction-policy?token=tok-a", json={"extract_places": False}).json()
    assert patched["extract_places"] is False and patched["extract_actors"] is True
    assert (
        client.get("/extraction-policy?token=tok-a").json()["extract_places"] is False
    )  # persisted
    # a string is refused, not coerced (bool("false") is True — it would turn the category ON)
    refused = client.patch("/extraction-policy?token=tok-a", json={"extract_places": "false"})
    assert refused.status_code == 400
    assert client.get("/extraction-policy?token=tok-a").json()["extract_places"] is False
    # operator-only (D-44)
    assert client.get("/extraction-policy?token=tok-b").status_code == 403
    assert client.patch("/extraction-policy?token=tok-b", json={}).status_code == 403


def test_a_revoked_token_stops_acting_on_its_open_socket() -> None:
    # D-39 named this residual: auth was checked once, before accept, so a revoked player's open
    # socket kept playing until it disconnected. Now the next message closes it.
    live = dict(_TOKENS)
    beats: list[str] = []

    async def campaign_exists(campaign_id: str) -> bool:
        return True

    async def run_beat(campaign_id: str, participant: str, text: str) -> AsyncIterator[str]:
        beats.append(text)
        yield "ok"

    deps = ServerDeps(
        resolve_participant=lambda token: live.get(token),
        campaign_exists=campaign_exists,
        run_beat=run_beat,
    )
    client = TestClient(create_app(deps))
    with client.websocket_connect("/campaigns/camp-1/play?token=tok-a") as ws:
        ws.send_json({"type": "intent", "text": "first"})
        _recv_until(ws, "beat_committed")
        del live["tok-a"]  # revoked (the registry evicts it from the resolve cache)
        ws.send_json({"type": "intent", "text": "second"})
        with pytest.raises(WebSocketDisconnect) as excinfo:
            _recv_until(ws, "beat_committed")
    assert excinfo.value.code == 4401 and beats == ["first"]


def test_the_upload_size_guard_covers_the_new_pack_routes() -> None:
    from uro_server.app import _is_pack_upload

    assert _is_pack_upload("/worlds/create") and _is_pack_upload("/worlds/w1/seed")
    assert _is_pack_upload("/worlds/validate")
    assert not _is_pack_upload("/worlds/import")  # a large JSON bundle, legitimately
    assert not _is_pack_upload("/worlds/w1/branches") and not _is_pack_upload("/worlds/seed")


def test_a_revoke_closes_the_revoked_players_idle_socket() -> None:
    # Review: the per-message re-check only fired when the revoked client SENT something, so an
    # idle revoked socket kept reading every broadcast and kept its seat in the turn ring.
    live = dict(_TOKENS)

    async def campaign_exists(campaign_id: str) -> bool:
        return True

    async def run_beat(campaign_id: str, participant: str, text: str) -> AsyncIterator[str]:
        yield "ok"

    async def revoke(token: str) -> bool:
        return live.pop(token, None) is not None

    deps = ServerDeps(
        resolve_participant=lambda token: live.get(token),
        campaign_exists=campaign_exists,
        run_beat=run_beat,
        revoke_token=revoke,
    )
    with (
        TestClient(create_app(deps)) as client,
        client.websocket_connect("/campaigns/camp-1/play?token=tok-a") as alice,
    ):
        _recv_until(alice, "participant_joined")
        with client.websocket_connect("/campaigns/camp-1/play?token=tok-b") as bob:
            _recv_until(alice, "participant_joined")
            r = client.post("/campaigns/camp-1/tokens/revoke?token=tok-b", json={"token": "tok-b"})
            assert r.json() == {"revoked": True, "closed_sockets": 1}
            with pytest.raises(WebSocketDisconnect) as excinfo:  # bob sent nothing
                _recv_until(bob, "never")
            assert excinfo.value.code == 4401
        # bob's client completes the close handshake (leaving the context, as a real client does);
        # the handler then leaves the turn ring and tells the table, like any disconnect
        left = _recv_until(alice, "participant_left")[-1]
        assert left["participant_id"] == "player-2"


class _QueueFeed:
    """A CommitFeed the test pushes into from its own thread (the app runs on TestClient's loop)."""

    def __init__(self) -> None:
        import queue

        self.q: Any = queue.Queue()
        self.connects = 0

    async def connect(self) -> None:
        self.connects += 1

    def __aiter__(self) -> AsyncIterator[Any]:
        return self._messages()

    async def _messages(self) -> AsyncIterator[Any]:
        import asyncio
        import queue

        while True:  # polled, so a cancelled consumer never leaves a thread blocked on the queue
            try:
                message = self.q.get_nowait()
            except queue.Empty:
                await asyncio.sleep(0.01)
                continue
            yield message

    async def close(self) -> None:
        pass


class _FeedStore(_Seated):
    """What a live feed checks a message against: the commits this database made (id → branch +
    events; None events = unreadable) and the branch each campaign plays on (default b1)."""

    def __init__(
        self,
        commits: dict[str, tuple[str, list[dict[str, Any]] | None]],
        branches: dict[str, str] | None = None,
    ) -> None:
        self.commits, self.branches = commits, branches or {}

    async def get_campaign(self, campaign_id: str) -> Campaign:
        branch = self.branches.get(campaign_id, "b1")
        return Campaign(campaign_id=campaign_id, world_id="w", branch_id=branch)

    async def pc_seats(self, campaign_id: str) -> list[str]:
        return []

    async def outbox_commit(self, commit_id: str) -> tuple[str, str] | None:
        return ("w", self.commits[commit_id][0]) if commit_id in self.commits else None

    async def commit_detail(self, world_id: str, commit_id: str) -> BundleCommit | None:
        if commit_id not in self.commits:
            return None
        events = self.commits[commit_id][1]
        if events is None:
            raise RuntimeError("unreadable commit")
        return BundleCommit(
            commit_id=commit_id,
            parent_id=None,
            depth=3,
            events=[
                BundleEvent(
                    event_id=f"e{n}", seq=n, event_type=e["event_type"], payload=e["payload"]
                )
                for n, e in enumerate(events)
            ],
        )


def _commit(commit_id: str, branch: str, *events: dict[str, Any]) -> Any:
    """A feed message — a notification only: the server reads the commit from its own store."""
    from uro_core.ports.outbox import OutboxMessage

    return OutboxMessage(
        seq=1,
        world_id="w",
        branch_id=branch,
        commit_id=commit_id,
        parent_id=None,
        depth=9,
        events=list(events),
    )


_BEAT = {
    "event_type": "BeatResolved",
    "payload": {"participant_id": "p9", "intent_text": "I pray", "narration": "Bells ring."},
}


def test_live_commits_reach_the_campaign_s_clients_without_its_secrets() -> None:
    # D-67: a commit made ANYWHERE (another server, the CLI) reaches the clients of every live
    # campaign on its branch, as a player may see it: the beats' narration, never raw events. The
    # feed message only says WHICH commit: one this database never made is dropped, and the frame
    # is built from the stored commit, never the message (review: NATS is not trusted).
    secret = {
        "event_type": "ClaimRecorded",
        "payload": {"statement": "the abbot lies", "truth": True},
    }
    deps = _fake_deps()
    deps.store = _FeedStore(  # type: ignore[assignment]
        {
            "c-own": ("b1", [_BEAT]),
            "c-other-branch": ("b2", [_BEAT]),
            "c-elsewhere": ("b1", [_BEAT, secret]),
            "c-skip": ("b1", []),
        }
    )
    deps.last_commit = lambda campaign_id: "c-own"  # what this server's own beat committed
    feed = _QueueFeed()
    with (
        TestClient(create_app(deps, commit_feed=feed)) as client,
        client.websocket_connect("/campaigns/camp-1/play?token=tok-a") as ws,
    ):
        _recv_until(ws, "participant_joined")
        ws.send_json({"type": "intent", "text": "I look around"})
        own = next(m for m in _recv_until(ws, "beat_committed") if m["type"] == "beat_committed")
        assert own["commit_id"] == "c-own"
        feed.q.put(_commit("c-other-branch", "b1", _BEAT))  # it CLAIMS b1; the store says b2
        feed.q.put(_commit("c-own", "b1", _BEAT))  # this server's own beat: already shown
        feed.q.put(_commit("c-forged", "b1", _BEAT))  # this database never made it
        feed.q.put(_commit("c-elsewhere", "b2"))  # mislabelled and empty: the store's copy wins
        feed.q.put(_commit("c-elsewhere", "b1", _BEAT))  # a relay's re-send: told once
        feed.q.put(_commit("c-skip", "b1"))  # a time-skip: no beat
        first = _recv_until(ws, "commit")[-1]
        assert first["commit_id"] == "c-elsewhere"  # nothing before it reached this campaign
        assert first["beats"] == [
            {"participant_id": "p9", "intent": "I pray", "narration": "Bells ring."}
        ]
        assert "events" not in first and "abbot" not in str(first)  # no truth values reach a player
        assert _recv_until(ws, "commit")[-1] == {
            "type": "commit",
            "commit_id": "c-skip",
            "branch_id": "b1",
            "depth": 3,
            "beats": [],
        }


def test_a_server_s_own_beat_still_reaches_other_campaigns_on_its_branch() -> None:
    # Review: the echo is skipped only for the campaign that PLAYED the beat — another campaign on
    # the same branch hasn't seen it and must be told.
    deps = _fake_deps()
    deps.store = _FeedStore({"c-own": ("b1", [_BEAT]), "c-next": ("b1", [])})  # type: ignore[assignment]

    async def campaign_exists(campaign_id: str) -> bool:
        return campaign_id in ("camp-1", "camp-2")

    deps.campaign_exists = campaign_exists
    deps.last_commit = lambda campaign_id: "c-own" if campaign_id == "camp-1" else None
    feed = _QueueFeed()
    with (
        TestClient(create_app(deps, commit_feed=feed)) as client,
        client.websocket_connect("/campaigns/camp-1/play?token=tok-a") as player,
        client.websocket_connect("/campaigns/camp-2/play?token=tok-b") as neighbour,
    ):
        _recv_until(player, "participant_joined")
        _recv_until(neighbour, "participant_joined")
        player.send_json({"type": "intent", "text": "I ring the bell"})
        _recv_until(player, "beat_committed")
        feed.q.put(_commit("c-own", "b1"))
        feed.q.put(_commit("c-next", "b1"))
        assert _recv_until(neighbour, "commit")[-1]["commit_id"] == "c-own"
        assert _recv_until(player, "commit")[-1]["commit_id"] == "c-next"  # never its own again


def test_the_live_feed_survives_a_bad_commit_and_a_dropped_connection(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Review: the feed task used to end for good when NATS dropped; now it reconnects with backoff,
    # and one commit it can't read never stops the rest.
    import uro_server.app as app_module

    monkeypatch.setattr(app_module, "_FEED_RETRY_S", 0.01)

    class _DropsOnce(_QueueFeed):
        def __aiter__(self) -> AsyncIterator[Any]:
            return self._dropped() if self.connects < 2 else self._messages()

        async def _dropped(self) -> AsyncIterator[Any]:
            raise ConnectionError("nats went away")
            yield  # (an async generator)

    deps = _fake_deps()
    deps.store = _FeedStore({"c-bad": ("b1", None), "c-late": ("b1", [_BEAT])})  # type: ignore[assignment]
    feed = _DropsOnce()
    with (
        TestClient(create_app(deps, commit_feed=feed)) as client,
        client.websocket_connect("/campaigns/camp-1/play?token=tok-a") as ws,
    ):
        _recv_until(ws, "participant_joined")
        feed.q.put(_commit("c-bad", "b1"))
        feed.q.put(_commit("c-late", "b1"))
        assert _recv_until(ws, "commit")[-1]["commit_id"] == "c-late"
    assert feed.connects == 2  # once at startup, once after the drop


def test_the_lifespan_runs_hooks_and_always_closes(recwarn: pytest.WarningsRecorder) -> None:
    # Review: with a lifespan, FastAPI skips `on_event` hooks — an embedder copying v0.7's `uro
    # serve` wiring would never open its store — and a feed that failed to close (NATS mid-
    # reconnect) skipped `shutdown`, leaving the store open.
    calls: list[str] = []

    async def startup() -> None:
        calls.append("startup")

    async def shutdown() -> None:
        calls.append("shutdown")

    class _BadClose(_QueueFeed):
        async def close(self) -> None:
            calls.append("feed-close")
            raise ConnectionError("nats is reconnecting")

    app = create_app(_fake_deps(), commit_feed=_BadClose(), startup=startup, shutdown=shutdown)

    @app.on_event("startup")
    async def embedder_start() -> None:
        calls.append("hook-start")

    @app.on_event("shutdown")
    def embedder_stop() -> None:  # a sync hook works too
        calls.append("hook-stop")

    with TestClient(app):
        pass
    assert calls == ["startup", "hook-start", "feed-close", "hook-stop", "shutdown"]

    calls.clear()

    async def broken_startup() -> None:
        calls.append("startup")
        raise RuntimeError("database is down")

    with (
        pytest.raises(RuntimeError),
        TestClient(create_app(_fake_deps(), startup=broken_startup, shutdown=shutdown)),
    ):
        pass
    assert calls == ["startup", "shutdown"]  # a half-done startup is still closed


def test_a_role_binding_takes_a_reasoning_effort() -> None:
    # D-71 over the API: stored with the binding, validated, and listed back.
    client = _reg_client()
    conn_id = client.post(
        "/providers?token=tok-a", json={"name": "oai", "provider": "openai"}
    ).json()["id"]
    ok = client.put(
        "/providers/roles/extractor?token=tok-a",
        json={"connection_id": conn_id, "model": "gpt-5.6-luna", "reasoning_effort": "low"},
    )
    assert ok.status_code == 200 and ok.json()["reasoning_effort"] == "low"
    roles = client.get("/providers?token=tok-a").json()["roles"]
    assert any(r["role"] == "extractor" and r["reasoning_effort"] == "low" for r in roles)
    bad = client.put(
        "/providers/roles/extractor?token=tok-a",
        json={"connection_id": conn_id, "model": "gpt-5.6-luna", "reasoning_effort": "turbo"},
    )
    assert bad.status_code == 400


def test_a_reasoning_effort_must_be_a_string() -> None:
    # D-71 review: a number or a list reached `.strip()` and came back as a 500.
    client = _reg_client()
    conn_id = client.post(
        "/providers?token=tok-a", json={"name": "oai", "provider": "openai"}
    ).json()["id"]
    for bad in (3, ["low"], True):
        r = client.put(
            "/providers/roles/extractor?token=tok-a",
            json={"connection_id": conn_id, "model": "gpt-5.1", "reasoning_effort": bad},
        )
        assert r.status_code == 400, r.text


def test_state_rows_match_the_projection_catalog() -> None:
    # The state row models (uro_server.schemas) mirror _SNAPSHOT_TABLES column for column, so a
    # projection column added or renamed in the core fails here instead of 500ing a state read.
    from uro_core.adapters.postgres.projector import _SNAPSHOT_TABLES
    from uro_server.schemas import DiffSections, StateSections

    rows = {name: f.annotation for name, f in StateSections.model_fields.items()}
    assert set(rows) == set(_SNAPSHOT_TABLES) == set(DiffSections.model_fields)
    for section, columns in _SNAPSHOT_TABLES.items():
        row_model = StateSections.model_fields[section].annotation.__args__[0].__args__[0]  # type: ignore[union-attr]
        assert tuple(row_model.model_fields) == columns, section


def test_openapi_describes_every_response() -> None:
    # Every HTTP route publishes a response schema (not a bare "object"): a client can generate its
    # types from /openapi.json.
    spec = TestClient(create_app(_fake_deps())).get("/openapi.json").json()
    untyped = []
    for path, ops in spec["paths"].items():
        for method, op in ops.items():
            schema = op["responses"]["200"]["content"]["application/json"]["schema"]
            if schema in ({}, {"type": "object"}) or schema.get("additionalProperties") is True:
                untyped.append(f"{method.upper()} {path}")
    assert not untyped, untyped
    assert (
        len([op for ops in spec["paths"].values() for op in ops]) == 80
    )  # D-157: +1 (award); D-158: +3 (a ruleset's catalogue)

    # ...and every top-level response object is strict, so a hand-built one can't carry an
    # undeclared key (review: a reused core model dropped it silently).
    def resolve(schema: dict[str, Any]) -> dict[str, Any]:
        if "$ref" in schema:
            return spec["components"]["schemas"][schema["$ref"].rsplit("/", 1)[-1]]
        if schema.get("type") == "array":
            return resolve(schema["items"])
        return schema

    loose = [
        f"{method.upper()} {path}"
        for path, ops in spec["paths"].items()
        for method, op in ops.items()
        if resolve(op["responses"]["200"]["content"]["application/json"]["schema"]).get(
            "additionalProperties"
        )
        is not False
    ]
    assert not loose, loose


def test_a_hand_built_core_model_response_is_strict() -> None:
    # Review (D-74): a route returning a core model (POST /worlds builds World by hand) dropped an
    # undeclared key silently; the top-level core models are strict now, like the envelopes.
    from uro_server.schemas import WorldOut

    with pytest.raises(ValueError):
        WorldOut.model_validate({"world_id": "w", "main_branch_id": "b", "name": "n", "extra": 1})


# D-95: the pacing director's read


class _FakePacingStore(_Seated):
    """EngineStore stand-in for `/campaigns/{c}/pacing` (no live DB)."""

    def __init__(self, *, exists: bool = True) -> None:
        self._exists = exists

    async def get_campaign(self, campaign_id: str) -> Campaign | None:
        if not self._exists:
            return None
        return Campaign(campaign_id=campaign_id, world_id="w", branch_id="b:main")

    async def world_pacing(self, branch_id: str) -> dict[str, Any]:
        return {"quiet_after": 2, "every": 1}

    async def list_threads(self, branch_id: str) -> list[ThreadView]:
        return [
            ThreadView(
                thread_id="t:a", stakes="The wagons stopped.", state="active", provenance="author"
            ),
            ThreadView(
                thread_id="t:b", stakes="The heron is lost.", state="dormant", provenance="author"
            ),
        ]

    async def recent_beats(self, branch_id: str, limit: int) -> list[BeatResolvedPayload]:
        return [
            BeatResolvedPayload(
                beat_id=f"beat:{n}", participant_id="player-1", intent_text="i", narration="n"
            )
            for n in range(3)
        ]


def test_pacing_any_player_reads_the_quiet_plots() -> None:
    resp = TestClient(create_app(_operator_deps(_FakePacingStore()))).get(
        "/campaigns/c:1/pacing?token=tok-b"  # a plain player: thread stakes are player-safe
    )
    assert resp.status_code == 200
    body = resp.json()
    assert body["settings"] == {"quiet_after": 2, "every": 1}
    assert body["beats_read"] == 3
    assert [t["thread_id"] for t in body["threads"]] == ["t:a"]  # dormant ones aren't live
    assert body["threads"][0]["quiet_beats"] == 3 and body["threads"][0]["at_least"] is True
    assert body["next_paced"] == "t:a"


def test_pacing_404_for_an_unknown_campaign_and_401_without_a_token() -> None:
    app = create_app(_operator_deps(_FakePacingStore(exists=False)))
    assert TestClient(app).get("/campaigns/c:1/pacing?token=tok-b").status_code == 404
    assert TestClient(app).get("/campaigns/c:1/pacing?token=nope").status_code == 401


# D-98: what beat_committed carries beside the narration


def test_beat_committed_carries_the_beats_details() -> None:
    from uro_core.pipeline.engine import BeatResult, CheckOutcome, CreatedEntity, ThreadChange

    deps = _fake_deps()

    async def run_beat(campaign_id: str, participant: str, text: str) -> AsyncIterator[Any]:
        yield "The hatch cycles open."
        yield BeatResult(
            beat_id="beat:1",
            narration="The hatch cycles open.",
            commit_id="c:1",
            check_traces=["sneak: 14 vs AC 12 — success"],  # the trace stays off the wire
            outcomes=[CheckOutcome(actor_id="a:sam", affordance="sneak", outcome="success")],
            suggestions=["follow the drag marks"],
            mode="encounter",
            world_day=3,
            created=[CreatedEntity(kind="place", id="p:lock", name="The Dive Lock")],
            threads_changed=[
                ThreadChange(
                    thread_id="t:v",
                    stakes="Varga's fate.",
                    from_state="active",
                    to_state="resolved",
                )
            ],
        )

    deps.run_beat = run_beat
    with TestClient(create_app(deps)).websocket_connect("/campaigns/camp-1/play?token=tok-a") as ws:
        ws.send_json({"type": "intent", "text": "I slip through the hatch"})
        msgs = _recv_until(ws, "beat_committed")
    done = msgs[-1]
    assert done["narration"] == "The hatch cycles open."  # the result object is not narration
    assert done["checks"] == [{"actor_id": "a:sam", "affordance": "sneak", "outcome": "success"}]
    assert "AC" not in str(done)  # a sheet value in a trace never reaches a player (D-46)
    assert done["suggestions"] == ["follow the drag marks"]
    assert done["mode"] == "encounter" and done["world_day"] == 3
    assert done["created"] == [{"kind": "place", "id": "p:lock", "name": "The Dive Lock"}]
    assert done["threads_changed"] == [
        {
            "thread_id": "t:v",
            "stakes": "Varga's fate.",
            "from_state": "active",
            "to_state": "resolved",
        }
    ]
    assert not any("claim" in k for k in done)  # no claims: their truth is operator-only (D-45)


def test_a_beat_with_no_result_sends_no_details() -> None:
    with TestClient(create_app(_fake_deps())).websocket_connect(
        "/campaigns/camp-1/play?token=tok-a"
    ) as ws:
        ws.send_json({"type": "intent", "text": "I wait"})
        done = _recv_until(ws, "beat_committed")[-1]
    assert "checks" not in done and "created" not in done


# D-99: a removal closes the campaign's sockets and forgets its cached tokens


class _FakeRemovalStore(_Seated):
    async def get_campaign(self, campaign_id: str) -> Campaign | None:
        return Campaign(campaign_id=campaign_id, world_id="w", branch_id="b:side")

    async def get_branch(self, branch_id: str) -> BranchInfo | None:
        return BranchInfo(
            branch_id=branch_id, world_id="w", name="side", head_commit="c", head_depth=1
        )

    async def list_campaigns(self, world_id: str | None = None) -> list[Campaign]:
        return [Campaign(campaign_id="camp-1", world_id="w", branch_id="b:side")]

    async def delete_branch(
        self, branch_id: str, *, only_campaign: str | None = None
    ) -> dict[str, int]:
        return {"campaigns": 1, "branches": 1}

    async def pc_seats(self, campaign_id: str) -> list[str]:
        return []


def test_removing_a_campaign_closes_its_sockets_and_forgets_its_tokens() -> None:
    forgotten: list[set[str]] = []
    deps = _operator_deps(_FakeRemovalStore())
    deps.forget_campaigns = lambda ids: forgotten.append(ids) or 0
    client = TestClient(create_app(deps))
    with client.websocket_connect("/campaigns/camp-1/play?token=tok-b") as ws:
        r = client.delete("/campaigns/camp-1?token=tok-a")
        assert r.status_code == 200 and r.json()["removed"]["campaigns"] == 1
        with pytest.raises(WebSocketDisconnect) as closed:
            for _ in range(5):
                ws.receive_json()
        assert closed.value.code == 4404
    assert forgotten == [{"camp-1"}]
    assert client.delete("/campaigns/camp-1?token=tok-b").status_code == 403  # a player can't


def test_the_token_registry_forgets_removed_campaigns() -> None:
    from uro_server.sessions import TokenRegistry, _hash

    reg = TokenRegistry(None, {})
    reg._cache[_hash("t1")] = ("bob", "camp-1")
    reg._cache[_hash("t2")] = ("cy", "camp-2")
    assert reg.forget_campaigns({"camp-1"}) == 1
    assert reg.resolve("t1") is None and reg.resolve("t2") == "cy"


def test_beat_checks_arrive_before_the_narration() -> None:
    from uro_core.pipeline.engine import BeatMechanics, CheckOutcome

    deps = _fake_deps()

    async def run_beat(campaign_id: str, participant: str, text: str) -> AsyncIterator[Any]:
        yield BeatMechanics(
            mode="encounter",
            outcomes=[CheckOutcome(actor_id="a:sam", affordance="shove", outcome="partial")],
        )
        yield "The diver staggers."

    deps.run_beat = run_beat
    with TestClient(create_app(deps)).websocket_connect("/campaigns/camp-1/play?token=tok-a") as ws:
        ws.send_json({"type": "intent", "text": "I shove past", "id": "i-1"})
        msgs = _recv_until(ws, "beat_committed")
    types = [m["type"] for m in msgs]
    assert types.index("beat_checks") < types.index("narration_chunk")
    checks = next(m for m in msgs if m["type"] == "beat_checks")
    assert checks["mode"] == "encounter" and checks["intent_id"] == "i-1"
    assert checks["checks"] == [{"actor_id": "a:sam", "affordance": "shove", "outcome": "partial"}]
    assert msgs[-1]["narration"] == "The diver staggers."


async def test_the_server_hands_on_the_roll_before_the_narrator_speaks(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # D-148: `engine_deps` kept the roll until the first chunk of the story arrived
    import asyncio

    from uro_core.pipeline.engine import BeatMechanics, Engine
    from uro_core.providers.adapters.stub import StubProvider
    from uro_core.providers.router import ProviderRouter
    from uro_core.timeline.models import RulesetPin
    from uro_server.app import engine_deps

    speak = asyncio.Event()
    rolled = BeatMechanics(mode="freeroam", outcomes=[])

    async def stream(self: Engine, *args: Any, on_mechanics: Any, **kw: Any) -> AsyncIterator[str]:
        on_mechanics(rolled)
        await speak.wait()
        yield "The lock gives."

    class _Store:
        async def get_campaign(self, campaign_id: str) -> Campaign:
            return Campaign(campaign_id=campaign_id, world_id="w", branch_id="b", ruleset_id="")

        async def world_ruleset(self, branch_id: str) -> RulesetPin:
            return RulesetPin()

    monkeypatch.setattr(Engine, "run_beat_stream", stream)
    engine = Engine(_Store(), ProviderRouter(bindings={}, default=StubProvider()))  # type: ignore[arg-type]
    beat = engine_deps(_Store(), engine, _TOKENS).run_beat("camp-1", "p", "I pick it")  # type: ignore[arg-type]
    assert await asyncio.wait_for(anext(beat), 5) == rolled
    speak.set()
    assert [chunk async for chunk in beat] == ["The lock gives."]


def test_a_fight_turn_action_rides_an_intent_and_a_refusal_says_what_to_do() -> None:
    # D-112: a fight played turn by turn takes the player's choice as the intent's `action`; one
    # that can't be played is answered with the legal actions, settles the intent, and commits
    # nothing (no beat_committed, no beat_failed)
    from uro_core.pipeline.encounter import ChoiceRefused
    from uro_core.rulesets.base import ActionSpec

    deps = _fake_deps()
    seen: list[Any] = []

    async def run_beat(
        campaign_id: str, participant: str, text: str, action: Any = None
    ) -> AsyncIterator[Any]:
        seen.append((text, action))
        if action is None or action.get("kind") != "strike":
            raise ChoiceRefused(
                "your character is in a fight: choose one of its actions",
                [ActionSpec(kind="strike", targets=["a:brute"]), ActionSpec(kind="flee")],
            )
        yield "Steel rings."

    deps.run_beat = run_beat
    with TestClient(create_app(deps)).websocket_connect("/campaigns/camp-1/play?token=tok-a") as ws:
        ws.send_json({"type": "intent", "text": "I look around", "id": "i-1"})
        refused = _recv_until(ws, "encounter_action_refused")[-1]
        assert refused["intent_id"] == "i-1" and "fight" in refused["reason"]
        assert refused["legal_actions"] == [
            {"kind": "strike", "targets": ["a:brute"]},
            {"kind": "flee", "targets": []},
        ]
        ws.send_json(
            {"type": "intent", "action": {"kind": "strike", "target_id": "a:brute"}, "id": "i-2"}
        )
        committed = _recv_until(ws, "beat_committed")[-1]
    assert committed["intent"] == "strike a:brute"  # words stand in for a text-less action
    assert seen[-1] == ("strike a:brute", {"kind": "strike", "target_id": "a:brute"})


def test_a_choose_frame_answers_a_choice_without_taking_a_turn() -> None:
    # D-113: `choose` answers a choice left on the sender's own character; refused answers say
    # why with problems; neither is a beat (no beat_started, no arbiter turn)
    from uro_core.rulesets.base import CharSpecError, SpecProblem

    deps = _fake_deps()
    answered: list[Any] = []

    async def answer_choice(campaign_id: str, participant: str, choice_id: str, answer: Any) -> Any:
        answered.append((participant, choice_id, answer))
        if answer.get("ability") != "CON":
            raise CharSpecError([SpecProblem(loc=["answer", "ability"], message="bad")])
        return {"choices": []}

    deps.answer_choice = answer_choice
    with TestClient(create_app(deps)).websocket_connect("/campaigns/camp-1/play?token=tok-a") as ws:
        ws.send_json(
            {"type": "choose", "choice_id": "raise", "answer": {"ability": "X"}, "id": "c1"}
        )
        refused = _recv_until(ws, "choice_refused")[-1]
        assert refused["intent_id"] == "c1" and refused["problems"][0]["loc"] == [
            "answer",
            "ability",
        ]
        ws.send_json(
            {"type": "choose", "choice_id": "raise", "answer": {"ability": "CON"}, "id": "c2"}
        )
        msgs = _recv_until(ws, "choice_answered")
    assert msgs[-1]["choices"] == [] and msgs[-1]["intent_id"] == "c2"
    assert not any(m["type"] == "beat_started" for m in msgs)
    assert answered[-1] == ("player-1", "raise", {"ability": "CON"})


def test_a_rulesets_words_can_be_looked_up_and_its_creatures_only_by_an_operator() -> None:
    # D-158
    deps = _fake_deps()
    deps.is_admin = lambda t: t == "tok-b"
    client = TestClient(create_app(deps))

    def get(path: str, token: str = "tok-a") -> Any:
        url = f"/rulesets/uro-5e/catalogue{path}"
        return client.get(url, headers={"Authorization": f"Bearer {token}"})

    top = get("").json()
    assert "Creative Commons" in top["credits"]
    assert "spells" in {k["kind"] for k in top["kinds"]}
    assert len(get("/spells").json()["entries"]) == 339
    assert get("/spells/fireball").json()["entry"]["level"] == 3
    assert get("/spells/nope").status_code == 404 and get("/nope").status_code == 404
    assert get("/creatures").status_code == 403 and get("/creatures/ogre").status_code == 403
    assert get("/creatures/ogre", "tok-b").json()["entry"]["name"] == "Ogre"
    assert client.get("/rulesets/uro-5e/catalogue").status_code == 401
    bare = client.get(
        "/rulesets/uro-basic/catalogue", headers={"Authorization": "Bearer tok-a"}
    ).json()
    assert bare["kinds"] == [] and bare["credits"] == ""


def test_an_award_is_an_operators_to_give() -> None:
    # D-157
    deps = _fake_deps()
    given: list[Any] = []

    async def award(campaign_id: str, participant: str, data: dict[str, Any]) -> dict[str, Any]:
        given.append((participant, data))
        raise KeyError("no character")

    deps.award = award
    deps.is_admin = lambda t: t == "tok-b"
    client = TestClient(create_app(deps))

    def post(token: str, body: dict[str, Any]) -> int:
        return client.post(
            "/campaigns/camp-1/character/award",
            headers={"Authorization": f"Bearer {token}"},
            json=body,
        ).status_code

    assert post("tok-a", {"award": {"levels": 1}}) == 403 and given == []
    assert post("tok-b", {"award": 3}) == 400 and post("tok-b", {}) == 400
    assert post("tok-b", {"award": {"levels": 1}, "participant": "player-1"}) == 404
    assert given == [("player-1", {"levels": 1})]


def _handler_inputs() -> dict[tuple[str, str], tuple[set[str], set[str], bool]]:
    """Each route handler's (query params, body fields, takes a JSON body), read from its source,
    including the shared helpers that read for it (`_parse_limit`, `_call_scope`, `_effort_field`).
    """
    import ast
    import inspect

    import uro_server.app as app_module

    tree = ast.parse(inspect.getsource(app_module))
    helpers = {
        "_parse_limit": ({"limit"}, set()),
        "_call_scope": ({"stage", "world", "campaign"}, set()),
        "_effort_field": (set(), {"reasoning_effort"}),
        "_spec_field": (set(), {"spec"}),  # D-112 review: helpers that read the body
        "_game_fields": (set(), {"ruleset", "ruleset_config"}),
        "_require": (set(), set()),  # its key is read below
    }
    out = {}
    for fn in ast.walk(tree):
        if not isinstance(fn, ast.AsyncFunctionDef):
            continue
        route = None
        for d in fn.decorator_list:
            if (
                isinstance(d, ast.Call)
                and isinstance(d.func, ast.Attribute)
                and d.func.attr in ("get", "post", "patch", "put", "delete")
            ):
                route = (d.func.attr.upper(), d.args[0].value)
        if route is None:
            continue
        query, body = set(), set()
        body_names = (
            {
                a.arg
                for a, default in zip(
                    fn.args.args[-len(fn.args.defaults) :], fn.args.defaults, strict=True
                )
                if isinstance(default, ast.Call) and getattr(default.func, "id", "") == "Body"
            }
            if fn.args.defaults
            else set()
        )
        for n in ast.walk(fn):
            if isinstance(n, ast.Call):
                f = n.func
                const = n.args[0].value if n.args and isinstance(n.args[0], ast.Constant) else None
                if isinstance(f, ast.Attribute) and f.attr == "get" and const is not None:
                    if isinstance(f.value, ast.Attribute) and f.value.attr == "query_params":
                        query.add(const)
                    elif isinstance(f.value, ast.Name) and f.value.id in body_names:
                        body.add(const)
                if isinstance(f, ast.Name) and f.id in helpers:
                    q, b = helpers[f.id]
                    query |= q
                    body |= b
                    if f.id == "_require" and isinstance(n.args[1], ast.Constant):
                        body.add(n.args[1].value)
            if (
                isinstance(n, ast.Compare)
                and isinstance(n.left, ast.Constant)
                and any(isinstance(c, ast.Name) and c.id in body_names for c in n.comparators)
            ):
                body.add(n.left.value)
            if (
                isinstance(n, ast.Subscript)
                and isinstance(n.value, ast.Attribute)
                and n.value.attr == "query_params"
                and isinstance(n.slice, ast.Constant)
            ):
                query.add(n.slice.value)
        query.discard("token")  # a token is the security scheme's, on every route
        out[route] = (query, body, bool(body_names))
    return out


def test_openapi_describes_every_input() -> None:
    # A client generating its types from /openapi.json gets the inputs too: every query parameter
    # and body field a handler reads is declared (`uro_server.inputs`), and nothing is declared for
    # a route that doesn't exist.
    from uro_server.inputs import BODIES, QUERY

    found = _handler_inputs()
    assert set(QUERY) <= set(found) and set(BODIES) <= set(found)
    missing = []
    for route, (query, body, takes_body) in found.items():
        declared_q = {q.name for q in QUERY.get(route, [])}
        missing += [f"{route} ?{q}" for q in sorted(query - declared_q)]
        if takes_body and route not in BODIES:
            missing.append(f"{route} has a JSON body with no model")
        if route in BODIES:
            model = BODIES[route]
            names = {f.alias or k for k, f in model.model_fields.items()}
            missing += [f"{route} body.{b}" for b in sorted(body - names)]
    assert not missing, missing

    spec = TestClient(create_app(_fake_deps())).get("/openapi.json").json()
    log = spec["paths"]["/worlds/{world_id}/log"]["get"]
    assert {p["name"] for p in log["parameters"] if p["in"] == "query"} == {"branch", "limit"}
    fork = spec["paths"]["/worlds/{world_id}/branches"]["post"]["requestBody"]
    ref = fork["content"]["application/json"]["schema"]["$ref"].rsplit("/", 1)[-1]
    assert set(spec["components"]["schemas"][ref]["required"]) == {"name", "from_ref"}
    # a body a handler defaults to `{}` stays optional
    test = spec["paths"]["/providers/{connection_id}/test"]["post"]["requestBody"]
    assert test["required"] is False
    # every route but the liveness probe says how to send a token
    assert "security" not in spec["paths"]["/healthz"]["get"]
    assert spec["paths"]["/version"]["get"]["security"] == [{"bearer": []}, {"token": []}]
    assert set(spec["components"]["securitySchemes"]) == {"bearer", "token"}


# --- D-114: a fight's turn order beside the table's ---


def _fight_table(waits_on: dict[str, str]) -> tuple[ServerDeps, list[str]]:
    """Fake deps for a two-player table and one fight: `waits_on["who"]` is the participant the
    fight waits on, `waits_on["out"]` a player who isn't in it (default: both are). A beat by
    another fighter is refused, naming the character the fight waits on."""
    from uro_core.pipeline.encounter import ChoiceRefused

    deps = _fake_deps()
    played: list[str] = []

    async def run_beat(
        campaign_id: str, participant: str, text: str, action: Any = None
    ) -> AsyncIterator[Any]:
        fighting = participant != waits_on.get("out")
        if waits_on["who"] and fighting and participant != waits_on["who"]:
            raise ChoiceRefused("it is another's move", waiting_on=f"a:{waits_on['who']}")
        played.append(participant)
        if action is not None and waits_on.get("then") is not None:
            waits_on["who"] = waits_on["then"]  # the turn played, the fight now waits elsewhere
        yield "Steel rings."

    async def fight_status(campaign_id: str, participant: str | None) -> dict[str, Any] | None:
        if not waits_on["who"] or participant == waits_on.get("out"):
            return None
        return {
            "encounter_id": "e:1",
            "actor_id": f"a:{waits_on['who']}",
            "legal_actions": [],
            "participant_id": waits_on["who"],
        }

    deps.run_beat = run_beat  # type: ignore[assignment]
    deps.fight_status = fight_status
    return deps, played


def test_a_fight_turn_is_played_whoever_holds_the_tables_turn() -> None:
    from uro_core.session import PartyArbiter

    # player-1 holds the table's turn and isn't in the fight; player-2's strike will end it
    waits_on = {"who": "player-2", "then": "", "out": "player-1"}
    deps, played = _fight_table(waits_on)
    client = TestClient(create_app(deps, arbiter=PartyArbiter()))
    with (
        client.websocket_connect("/campaigns/camp-1/play?token=tok-a") as a,  # holds the turn
        client.websocket_connect("/campaigns/camp-1/play?token=tok-b") as b,
    ):
        _recv_until(a, "participant_joined")
        _recv_until(a, "participant_joined")
        # player-2 without an action is held by the table as ever
        b.send_json({"type": "intent", "text": "I look around"})
        assert _recv_until(b, "not_your_turn")[-1]["participant_id"] == "player-2"
        # with an action, on a fight that waits on their character, they play
        b.send_json({"type": "intent", "action": {"kind": "strike"}})
        assert _recv_until(b, "beat_committed")[-1]["participant_id"] == "player-2"
        # and the table's turn stayed with player-1
        a.send_json({"type": "intent", "text": "I look around"})
        assert _recv_from(a, "beat_committed", "player-1")["intent"] == "I look around"
    assert played == ["player-2", "player-1"]


def test_the_tables_turn_moves_on_from_a_holder_whose_fight_waits_on_another() -> None:
    # D-115: nobody has to send a doomed intent first. player-1 holds the table's turn and is in
    # a fight; once it waits on player-2, the turn passes to player-2 by itself.
    from uro_core.session import PartyArbiter

    waits_on = {"who": "player-1", "then": "player-2"}  # player-1 strikes, then it's player-2's
    deps, played = _fight_table(waits_on)
    client = TestClient(create_app(deps, arbiter=PartyArbiter()))
    with (
        client.websocket_connect("/campaigns/camp-1/play?token=tok-a") as a,  # holds the turn
        client.websocket_connect("/campaigns/camp-1/play?token=tok-b") as b,
    ):
        _recv_until(a, "participant_joined")
        _recv_until(a, "participant_joined")
        a.send_json({"type": "intent", "action": {"kind": "strike"}})
        assert _recv_until(a, "beat_committed")[-1]["participant_id"] == "player-1"
        b.send_json({"type": "intent", "text": "I press on"})  # no action needed: it is theirs
        assert _recv_from(b, "beat_committed", "player-2")["intent"] == "I press on"
        # That beat passed the turn to player-1, who can't use it (the fight still waits on
        # player-2), so it is player-2's again at once: they play on, never "not your turn".
        b.send_json({"type": "intent", "text": "and on"})
        assert _recv_from(b, "beat_committed", "player-2")["intent"] == "and on"
    assert played == ["player-1", "player-2", "player-2"]


def test_an_action_out_of_the_fights_order_is_still_held_by_the_table() -> None:
    from uro_core.session import PartyArbiter

    deps, played = _fight_table({"who": "player-1"})
    client = TestClient(create_app(deps, arbiter=PartyArbiter()))
    with (
        client.websocket_connect("/campaigns/camp-1/play?token=tok-a") as a,
        client.websocket_connect("/campaigns/camp-1/play?token=tok-b") as b,
    ):
        _recv_until(a, "participant_joined")
        _recv_until(a, "participant_joined")
        b.send_json({"type": "intent", "action": {"kind": "strike"}})
        assert _recv_until(b, "not_your_turn")[-1]["participant_id"] == "player-2"
    assert played == []


def test_the_tables_turn_never_rests_on_a_player_whose_fight_waits_on_another() -> None:
    # D-115: the fight already waits on player-2 when the table forms. player-1 sat down first
    # and would hold the turn; it is player-2's from the moment they join, with nothing sent.
    from uro_core.session import PartyArbiter

    deps, played = _fight_table({"who": "player-2"})
    client = TestClient(create_app(deps, arbiter=PartyArbiter()))
    with (
        client.websocket_connect("/campaigns/camp-1/play?token=tok-a") as a,
        client.websocket_connect("/campaigns/camp-1/play?token=tok-b") as b,
    ):
        _recv_until(a, "participant_joined")
        _recv_until(a, "participant_joined")
        b.send_json({"type": "intent", "text": "I press on"})  # free text: the turn is theirs
        assert _recv_from(b, "beat_committed", "player-2")["intent"] == "I press on"
    assert played == ["player-2"]


async def test_a_beat_that_finishes_after_the_turn_moved_on_doesnt_move_it_again() -> None:
    # D-115 review: a beat admitted while its sender held the turn may end after the server
    # passed that turn on; rotating again would skip the next player.
    from uro_core.session import PartyArbiter

    arbiter = PartyArbiter()
    for who in ("h", "n", "m"):
        await arbiter.note_joined("c", who)
    assert arbiter.holder("c") == "h"
    await arbiter.beat_committed("c", "h", "")  # the server passes h's turn on
    assert arbiter.holder("c") == "n"
    await arbiter.beat_committed("c", "h", "")  # h's own beat ends late: n keeps the turn
    assert arbiter.holder("c") == "n"
    await arbiter.beat_committed("c", "n", "")
    assert arbiter.holder("c") == "m"


# --- D-114: a ruleset described under given settings ---


def test_a_ruleset_is_described_under_the_settings_it_is_given() -> None:
    client = TestClient(create_app(_fake_deps()))
    game = {
        "definition": {
            "ratings": [{"key": "anger", "label": "Anger"}, {"key": "joy", "label": "Joy"}],
            "actions": [{"key": "sway", "uses": ["anger", "joy"], "triggers": ["coerce"]}],
        },
        "resolver": {"kind": "pool"},
    }
    resp = client.post(
        "/rulesets/describe?token=tok-b",  # any player: capability info, nothing saved
        json={"ruleset": "uro-composable", "ruleset_config": game},
    )
    assert resp.status_code == 200
    body = resp.json()
    assert [a["id"] for a in body["affordances"]] == ["sway.anger", "sway.joy"]
    assert body["affordances"][0]["trigger_categories"] == ["coerce"]
    assert set(body["spec_schema"]["properties"]["ratings"]["properties"]) == {"anger", "joy"}
    assert set(body["sheet_schema"]["properties"]["ratings"]["properties"]) == {"anger", "joy"}
    # under its defaults the same ruleset is a game with no checks
    bare = client.post("/rulesets/describe?token=tok-b", json={"ruleset": "uro-composable"})
    assert bare.json()["affordances"] == [] and bare.json()["spec_schema"]["properties"] == {}
    # the other built-ins describe themselves the same way
    basic = client.post("/rulesets/describe?token=tok-b", json={"ruleset": "uro-basic"})
    assert "persuade" in [a["id"] for a in basic.json()["affordances"]]


def test_describing_a_ruleset_refuses_what_the_ruleset_refuses() -> None:
    client = TestClient(create_app(_fake_deps()))
    url = "/rulesets/describe?token=tok-a"
    bad = client.post(
        url,
        json={
            "ruleset": "uro-composable",
            "ruleset_config": {"definition": {"actions": [{"key": "x", "uses": ["nope"]}]}},
        },
    )
    assert bad.status_code == 400 and "no rating 'nope'" in bad.json()["detail"]
    assert client.post(url, json={"ruleset": "no-such-game"}).status_code == 404
    assert client.post(url, json={}).status_code == 400
    assert (
        client.post("/rulesets/describe?token=nope", json={"ruleset": "uro-basic"}).status_code
        == 401
    )


def test_a_failed_fight_turn_out_of_the_tables_order_leaves_the_tables_turn_alone() -> None:
    from uro_core.session import PartyArbiter

    waits_on = {"who": "player-2", "out": "player-1"}  # the holder isn't in the fight
    deps, played = _fight_table(waits_on)
    inner = deps.run_beat

    async def run_beat(
        campaign_id: str, participant: str, text: str, action: Any = None
    ) -> AsyncIterator[Any]:
        if action is not None:
            raise RuntimeError("the model fell over")
        async for chunk in inner(campaign_id, participant, text, action):  # type: ignore[call-arg]
            yield chunk

    deps.run_beat = run_beat  # type: ignore[assignment]
    client = TestClient(create_app(deps, arbiter=PartyArbiter()))
    with (
        client.websocket_connect("/campaigns/camp-1/play?token=tok-a") as a,  # holds the turn
        client.websocket_connect("/campaigns/camp-1/play?token=tok-b") as b,
    ):
        _recv_until(a, "participant_joined")
        _recv_until(a, "participant_joined")
        b.send_json({"type": "intent", "action": {"kind": "strike"}})
        # (each frame is read on its sender's own socket: the test client runs every socket on
        # its own event loop, and a frame from another loop may not wake a waiting reader)
        assert _recv_until(b, "beat_failed")[-1]["participant_id"] == "player-2"
        a.send_json({"type": "intent", "text": "I look around"})  # still player-1's turn
        assert _recv_from(a, "beat_committed", "player-1")["intent"] == "I look around"
    assert played == ["player-1"]


def test_a_fault_reading_the_fight_leaves_the_tables_answer_and_the_socket() -> None:
    from uro_core.session import PartyArbiter

    deps, played = _fight_table({"who": ""})

    async def broken(campaign_id: str, participant: str | None) -> dict[str, Any] | None:
        raise ValueError("this server doesn't have that ruleset")

    deps.fight_status = broken
    client = TestClient(create_app(deps, arbiter=PartyArbiter()))
    with (
        client.websocket_connect("/campaigns/camp-1/play?token=tok-a") as a,
        client.websocket_connect("/campaigns/camp-1/play?token=tok-b") as b,
    ):
        _recv_until(a, "participant_joined")
        _recv_until(a, "participant_joined")
        b.send_json({"type": "intent", "action": {"kind": "strike"}})
        assert _recv_until(b, "not_your_turn")[-1]["participant_id"] == "player-2"
        b.send_json({"type": "intent", "text": "still here"})  # the socket is still open
        assert _recv_until(b, "not_your_turn")[-1]["text"] == "still here"
    assert played == []


# --- D-115: the chronicle says what each saved beat's commit said (Uro Loom request 24) ---


def test_the_world_chronicle_carries_each_beats_commit_without_anyones_dice() -> None:
    resp = TestClient(create_app(_operator_deps(_FakeUsageStore()))).get(
        "/worlds/w:1/chronicle?token=tok-a"
    )
    (beat,) = resp.json()["beats"]
    assert beat["narration"].startswith("Steel") and beat["commit_id"] == "c:1"
    assert beat["mode"] == "encounter" and beat["created"] == [] and beat["threads_changed"] == []
    assert beat["checks"] == [
        {"actor_id": "a:pc", "affordance": "attack", "outcome": "success", "player_view": None}
    ]


# --- what a client may send on the socket (D-140) ---


def test_a_frame_that_cant_be_read_is_answered_and_the_socket_lives() -> None:
    from uro_server.app import MAX_TEXT_CHARS

    with TestClient(create_app(_fake_deps())).websocket_connect(
        "/campaigns/camp-1/play?token=tok-a"
    ) as ws:
        _recv_until(ws, "participant_joined")
        for raw in ("not json", "[1, 2, 3]", "7", '{"type": "itent", "text": "hi", "id": "i-1"}'):
            ws.send_text(raw)
            frame = _recv_until(ws, "error")[-1]
            assert frame["reason"]
        assert frame["intent_id"] == "i-1" and "itent" in frame["reason"]
        ws.send_bytes(b"\xff\xfe")
        assert _recv_until(ws, "error")[-1]["reason"]
        ws.send_json({"type": "intent", "text": "  ", "id": "i-2"})
        refused = _recv_until(ws, "intent_rejected")[-1]
        assert refused["intent_id"] == "i-2" and "empty" in refused["reason"]
        ws.send_json({"type": "intent", "text": "x" * (MAX_TEXT_CHARS + 1)})
        refused = _recv_until(ws, "intent_rejected")[-1]
        assert str(MAX_TEXT_CHARS) in refused["reason"] and len(refused["text"]) == 200
        ws.send_json({"type": "table_talk", "text": "x" * (MAX_TEXT_CHARS + 1)})
        assert _recv_until(ws, "error")
        ws.send_json({"type": "intent", "text": "I look around"})
        assert _recv_until(ws, "beat_committed")


def test_a_player_with_no_character_here_is_refused_the_socket() -> None:
    class _Nobody(_FakeRemovalStore):
        async def has_seat(self, campaign_id: str, participant_id: str) -> bool:
            return False

    app = create_app(_operator_deps(_Nobody()))
    with (
        TestClient(app).websocket_connect("/campaigns/camp-1/play?token=tok-b") as ws,
        pytest.raises(WebSocketDisconnect) as closed,
    ):
        ws.receive_json()
    assert closed.value.code == 4403
    with TestClient(app).websocket_connect("/campaigns/camp-1/play?token=tok-a") as ws:
        assert _recv_until(ws, "participant_joined")  # an operator needs no seat


def test_a_page_elsewhere_cant_open_the_socket() -> None:
    def code(origin: str, allowed: list[str] | None = None) -> int | None:
        app = create_app(_fake_deps(), cors_origins=allowed)
        with TestClient(app).websocket_connect(
            "/campaigns/camp-1/play?token=tok-a", headers={"origin": origin}
        ) as ws:
            try:
                ws.receive_json()
            except WebSocketDisconnect as closed:
                return closed.code
            return None

    assert code("https://evil.example") == 4403
    assert code("null") == 4403
    assert code("http://testserver") is None  # the server's own pages
    assert code("http://localhost:5173", ["http://localhost:5173"]) is None
