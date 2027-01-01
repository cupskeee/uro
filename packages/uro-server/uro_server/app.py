"""The FastAPI shell (docs/08): transport, sessions, auth, wiring — NO engine logic.

Everything the engine does is reached through `ServerDeps` (a small port): token→participant
resolution, campaign existence, and a streaming beat runner. Production wires it to a connected
store + Engine (`engine_deps`); tests inject a fake — so the transport (auth, broadcast fan-out,
the WS play channel) is exercised without a live DB or model. The heavy engine path is tested
directly in uro-core.
"""

from __future__ import annotations

import asyncio
import contextlib
import io
import json
import logging
import secrets
import tempfile
import time
import zipfile
from collections.abc import AsyncIterator, Awaitable, Callable, Coroutine
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, Any

import httpx

if TYPE_CHECKING:  # annotation-only (from __future__ import annotations) — no runtime import
    from uro_core.engines.probe import ProbeReport
    from uro_core.ports.tokens import TokenInfo
    from uro_core.providers.router import ProviderRouter
    from uro_core.timeline.models import Campaign, RulesetPin
    from uro_core.worldpack.create import PackImport
    from uro_core.worldpack.models import WorldManifest, WorldPack

from fastapi import (
    Body,
    FastAPI,
    File,
    HTTPException,
    Request,
    UploadFile,
    WebSocket,
    WebSocketDisconnect,
)
from fastapi.encoders import jsonable_encoder
from fastapi.exceptions import RequestValidationError
from fastapi.middleware.cors import CORSMiddleware
from fastapi.routing import APIRoute
from pydantic import ValidationError
from starlette.exceptions import HTTPException as StarletteHTTPException
from starlette.responses import JSONResponse, Response
from starlette.websockets import WebSocketState
from uro_core.adapters.crypto import SecretsUnavailable
from uro_core.errors import ExportError, StaleStateError, UnboundParticipantError
from uro_core.export import BundleCommit, WorldBundle
from uro_core.pipeline.encounter import ChoiceRefused, TurnChoice
from uro_core.pipeline.engine import (
    NARRATION_DONE,
    BeatMechanics,
    BeatResult,
    Engine,
    rules_first,
)
from uro_core.ports.model_registry import ROLES
from uro_core.ports.outbox import CommitFeed, OutboxMessage
from uro_core.ports.projections import EngineStore
from uro_core.rulesets.base import CharSpecError
from uro_core.session import AdmitDecision, SoloArbiter, TurnArbiter, VoteCoordinator
from uro_core.timeline.beats import BeatRecord, for_players, without_views
from uro_core.timeline.models import FORK_TIME_SKIP, World
from uro_core.timeline.story import SCOPES, story_state
from uro_core.worldpack.create import SeedResult

from uro_server import schemas as S
from uro_server.inputs import unknown_keys
from uro_server.sessions import SessionHub, TokenRegistry

logger = logging.getLogger("uro_server")


def _out(model: Any) -> dict[str, Any]:
    """A route's response schema (`uro_server.schemas`): FastAPI validates every response against
    it and publishes it in `/openapi.json`; a key the handler leaves out stays out."""
    return {"response_model": model, "response_model_exclude_unset": True}


def _bearer_token(request: Request) -> str:
    """Extract a bearer token from the Authorization header, or ''."""
    auth = request.headers.get("authorization", "")
    return auth[7:] if auth.lower().startswith("bearer ") else ""


async def _branch_ref(store: Any, world_id: str, ref: Any) -> Any:
    """A world's branch by name or by id — every route that takes a branch takes either. A name
    wins over an id (names are what people type); an id from another world is no such branch."""
    if not isinstance(ref, str) or not ref:
        raise HTTPException(status_code=400, detail="branch must be a branch name or id")
    branch = await store.get_branch_by_name(world_id, ref)
    if branch is None:
        by_id = await store.get_branch(ref)
        branch = by_id if by_id is not None and by_id.world_id == world_id else None
    if branch is None:
        raise HTTPException(status_code=404, detail=f"no such branch: {ref}")
    return branch


_MAX_PACK_BYTES = 20 * 1024 * 1024  # 20 MB — an authored world pack is small; cap untrusted input
_MAX_UNCOMPRESSED_BYTES = 100 * 1024 * 1024  # 100 MB — the DECOMPRESSED-size cap (zip-bomb guard)

# The non-omniscient scene projections a PLAYER may read via GET /campaigns/{c}/state (D-45): a
# player token is restricted to these; `claims` (truth values), `beliefs` (hidden), `sheets`,
# `items`, `edges`, `counters`, `snapshots` carry GM ground truth → operator-only. The whole
# epistemic thesis collapses if a player can read the raw truth-tagged log (D-45).
_PLAYER_SAFE_SECTIONS = frozenset({"actors", "threads", "places", "factions", "pcs"})

# The multipart pack-UPLOAD routes. FastAPI spools the whole body during form parsing — BEFORE a
# handler's operator gate or the `_safe_extract_pack` cap — so an oversized upload is rejected up
# front by Content-Length (below). NOT `/worlds/import`: that's a JSON bundle, legitimately large.
_PACK_UPLOAD_PATHS = frozenset(
    {"/worlds/validate", "/worlds/parse", "/worlds/backfill", "/worlds/probe", "/worlds/create"}
)


# The longest text a player may send at once (D-140): an intent, table talk, a note. An intent is
# kept for good and read back into later prompts, so one without a limit could fill the model's
# whole window for as many turns as recall reaches back.
MAX_TEXT_CHARS = 8000


def _why(exc: BaseException) -> str:
    """An exception's own words. `str` of a KeyError is its repr, quotes and all."""
    return str(exc.args[0]) if isinstance(exc, KeyError) and exc.args else str(exc)


def _too_long(text: str) -> str | None:
    if len(text) <= MAX_TEXT_CHARS:
        return None
    return f"that is {len(text)} characters long; the most is {MAX_TEXT_CHARS}"


def _is_json(content_type: str) -> bool:
    """Whether FastAPI reads a body of this type as JSON: in any case, `+json` types included."""
    kind = content_type.partition(";")[0].strip().lower()
    main, _, sub = kind.partition("/")
    return main == "application" and (sub == "json" or sub.endswith("+json"))


class _StrictRoute(APIRoute):
    """A route that refuses a JSON body with a key nothing reads (D-142, `inputs.unknown_keys`)."""

    def get_route_handler(self) -> Callable[[Request], Coroutine[Any, Any, Response]]:
        handle = super().get_route_handler()

        async def strict(request: Request) -> Response:
            if _is_json(request.headers.get("content-type", "")):
                try:
                    body = await request.json()
                except (ValueError, RecursionError):  # not JSON: FastAPI's own answer says so
                    body = None
                problem = unknown_keys(request.method, self.path_format, body)
                if problem is not None:
                    raise HTTPException(status_code=400, detail=problem)
            return await handle(request)

        return strict


async def _refusal(request: Request, exc: Exception) -> JSONResponse:
    """Every refusal in one shape (D-142): `error: {status, message, problems}`, beside the
    `detail` each route has always sent."""
    headers = None
    if isinstance(exc, RequestValidationError):
        status, detail = 422, jsonable_encoder(exc.errors())
        problems = [{"loc": list(e["loc"]), "message": e["msg"]} for e in exc.errors()]
        message = "; ".join(p["message"] for p in problems) or "invalid request"
    else:
        assert isinstance(exc, StarletteHTTPException)
        status, detail, headers = exc.status_code, exc.detail, exc.headers
        located: Any = detail  # a refused spec's is `{message, problems}`
        if isinstance(located, dict):
            message = str(located.get("message", "refused"))
            problems = list(located.get("problems") or [])
        else:
            message, problems = str(detail), []
    return JSONResponse(
        {"detail": detail, "error": {"status": status, "message": message, "problems": problems}},
        status_code=status,
        headers=headers,
    )


async def _refuse(ws: WebSocket, code: int) -> None:
    """Close a play socket with one of the documented codes (D-107): accepted first, so the code
    reaches the client instead of a bare HTTP 403 handshake rejection. A client that left during
    the handshake has nobody to tell."""
    with contextlib.suppress(RuntimeError):
        await ws.accept()
        await ws.close(code=code)


def _is_pack_upload(path: str) -> bool:
    """A pack-upload route, including `/worlds/{w}/seed` (the world id is in the path)."""
    parts = path.split("/")
    return path in _PACK_UPLOAD_PATHS or (
        len(parts) == 4 and parts[1] == "worlds" and parts[3] == "seed"
    )


def _safe_extract_pack(data: bytes, dest: Path) -> Path:
    """Extract an uploaded pack `.zip` into `dest` (ZIP-SLIP-SAFE) and return the pack root — the
    dir holding `world.toml` (the archive root, or a single top-level subdir). Raises
    HTTPException on a too-large / non-zip / path-escaping / zip-bomb / rootless archive (BE-6).
    The compressed cap alone does NOT bound a zip bomb (a few KB → GBs), so extraction runs
    member-by-member with a cumulative DECOMPRESSED-byte cap on the bytes actually written (never
    trusting the central-directory sizes, which are attacker-controlled)."""
    if len(data) > _MAX_PACK_BYTES:
        raise HTTPException(status_code=413, detail="pack archive too large")
    try:
        zf = zipfile.ZipFile(io.BytesIO(data))
    except zipfile.BadZipFile as exc:
        raise HTTPException(status_code=400, detail="upload must be a .zip of the pack") from exc
    dest_root = dest.resolve()
    written = 0
    for member in zf.infolist():
        target = (dest / member.filename).resolve()
        if not (target == dest_root or dest_root in target.parents):  # zip-slip guard
            raise HTTPException(
                status_code=400, detail=f"unsafe path in archive: {member.filename!r}"
            )
        if member.is_dir():
            continue
        target.parent.mkdir(parents=True, exist_ok=True)
        with zf.open(member) as src, open(target, "wb") as out:
            while chunk := src.read(65536):
                written += len(chunk)
                if written > _MAX_UNCOMPRESSED_BYTES:  # zip-bomb: abort mid-stream, don't fill disk
                    raise HTTPException(status_code=413, detail="pack expands too large")
                out.write(chunk)
    if (dest / "world.toml").is_file():
        return dest
    subdirs = [d for d in dest.iterdir() if d.is_dir()]
    if len(subdirs) == 1 and (subdirs[0] / "world.toml").is_file():
        return subdirs[0]
    raise HTTPException(status_code=400, detail="no world.toml found in the archive")


_FEED_RETRY_S = 1.0  # first wait before reconnecting a failed live commit feed; doubles to 30s


def _effort_field(body: dict[str, Any]) -> str | None:
    """A request body's optional `reasoning_effort` (D-71): a string or absent, else a 400 — a
    number or a list used to reach `.strip()` and come back as a 500 (review)."""
    raw = body.get("reasoning_effort")
    if raw is not None and not isinstance(raw, str):
        raise HTTPException(status_code=400, detail="reasoning_effort must be a string")
    return raw


def _spec_field(body: dict[str, Any]) -> dict[str, Any] | None:
    """A body's optional character `spec` (D-112): an object or absent, else a 400."""
    spec = body.get("spec")
    if spec is not None and not isinstance(spec, dict):
        raise HTTPException(status_code=400, detail="spec must be an object")
    return spec


def _game_fields(body: dict[str, Any]) -> tuple[str | None, dict[str, Any] | None]:
    """A body's optional `ruleset` (an id) and `ruleset_config` (an object) (D-112): a campaign's
    own game. Absent = inherit, as before."""
    rid, config = body.get("ruleset"), body.get("ruleset_config")
    if rid is not None and (not isinstance(rid, str) or not rid):
        raise HTTPException(status_code=400, detail="ruleset must be a ruleset id")
    if config is not None and not isinstance(config, dict):
        raise HTTPException(status_code=400, detail="ruleset_config must be an object")
    return rid, config


def _spec_refused(exc: CharSpecError) -> HTTPException:
    """A refused character spec as a 400 whose detail names each problem, located in the spec, so a
    character form can mark the field (`{message, problems: [{loc, message}]}`)."""
    return HTTPException(
        status_code=400,
        detail={"message": str(exc), "problems": [p.model_dump() for p in exc.problems]},
    )


async def _call(hook: Callable[[], Any]) -> None:
    """Run a startup/shutdown hook that may be sync or async (FastAPI accepts both)."""
    result = hook()
    if asyncio.iscoroutine(result):
        await result


class _Announced:
    """Which campaigns' clients have already been told about which commit — as `beat_committed`,
    `outcome_recorded`, or a `commit` frame — so the live feed (D-67) tells each campaign once:
    never echoing a server's own beat to the campaign that played it, still telling another
    campaign on the same branch, and swallowing a relay's re-send. Bounded to the most recent `cap`
    commits."""

    def __init__(self, cap: int = 65536) -> None:
        self._seen: dict[str, set[str]] = {}
        self._cap = cap

    def add(self, commit_id: str | None, campaign_id: str) -> None:
        if not commit_id:
            return
        self._seen.setdefault(commit_id, set()).add(campaign_id)
        while len(self._seen) > self._cap:
            self._seen.pop(next(iter(self._seen)))

    def told(self, commit_id: str, campaign_id: str) -> bool:
        return campaign_id in self._seen.get(commit_id, ())


def _commit_frame(commit: BundleCommit, branch_id: str) -> dict[str, Any]:
    """A commit as a PLAYER may see it (D-45): its coordinates and the narration of its beats —
    prose every player already reads — never its raw events (truth values, hidden beliefs). Built
    from the STORE's copy of the commit, never from the feed message. A commit with no beat (a
    reaction, a time-skip) still says the world changed, so a client knows to refetch."""
    beats = [
        {
            "participant_id": e.payload.get("participant_id", ""),
            "intent": e.payload.get("intent_text", ""),
            "narration": e.payload.get("narration", ""),
        }
        for e in commit.events
        if e.event_type == "BeatResolved"
    ]
    return {
        "type": "commit",
        "commit_id": commit.commit_id,
        "branch_id": branch_id,
        "depth": commit.depth,
        "beats": beats,
    }


class _CodexPendingStore:
    """In-memory pending Codex logins: `login_id -> {device_auth_id, user_code, name, expires_at}`.

    Single-process (the server runs one process; a multi-worker deploy would need shared state, like
    nano-abi's note). Holds only the poll handles between `start` and `poll` — never a token — and
    prunes expired entries lazily. `login_id` is an unguessable random handle."""

    def __init__(self) -> None:
        self._items: dict[str, dict[str, Any]] = {}

    def put(self, data: dict[str, Any]) -> str:
        login_id = secrets.token_urlsafe(18)
        self._items[login_id] = data
        return login_id

    def get(self, login_id: str) -> dict[str, Any] | None:
        item = self._items.get(login_id)
        if item is not None and item.get("expires_at", 0.0) < time.time():
            self._items.pop(login_id, None)
            return None
        return item

    def pop(self, login_id: str) -> None:
        self._items.pop(login_id, None)


@dataclass
class ServerDeps:
    """The seam between the transport shell and the engine (docs/01: server sees only ports)."""

    resolve_participant: Callable[[str], str | None]  # bearer token → participant_id (None = deny)
    campaign_exists: Callable[[str], Awaitable[bool]]
    # (campaign, participant, intent) → (D-100) the BeatMechanics first, when a check or a fight
    # resolved, then the narration chunks, then (D-98) the committed beat's BeatResult last
    run_beat: Callable[[str, str, str], AsyncIterator[str | BeatResult | BeatMechanics]]
    # Chronicler mode (D-25): distill an external game's outcome bundle → committed events.
    report_outcome: Callable[[str, dict[str, Any]], Awaitable[dict[str, Any]]] | None = None
    # campaign → the commit its last beat run here made (D-67): sent with `beat_committed`, and
    # remembered so the live commit feed doesn't push this server's own beat back to its clients
    last_commit: Callable[[str], str | None] | None = None
    # which campaigns were already told about which commit (filled when a commit is APPENDED, so a
    # fast relay can't beat it, D-67 review)
    announced: _Announced = field(default_factory=_Announced)
    # Management surface (docs/18 B3): the EngineStore port (a Protocol — the server still sees only
    # ports) powers the CRUD/read endpoints; `advance_time` runs an engine-backed time-skip+agendas.
    # None → those endpoints return 501 (a fake-deps test that only exercises play/outcome).
    store: EngineStore | None = None
    advance_time: Callable[[str, int, bool], Awaitable[dict[str, Any]]] | None = None
    # (campaign, thread, state) → the game sets a plot's state; the world's rules react (D-102)
    set_thread_state: Callable[[str, str, str], Awaitable[dict[str, Any]]] | None = None
    # D-157: growth a game gives a character: (campaign_id, participant, the ruleset's own award)
    award: Callable[[str, str, dict[str, Any]], Awaitable[dict[str, Any]]] | None = None
    # Branch-scoped time-skip + downtime agendas (BE-2 fork `--time-skip-days`): engine.agenda_tick
    # on a raw branch id (a fork has no campaign), returning the new in-fiction day. None → fork's
    # optional time-skip leg returns 501.
    advance_branch_time: Callable[[str, int], Awaitable[int]] | None = None
    # Dry-run a beat (BE-5): run the full pipeline and return the would-be events WITHOUT committing
    # (campaign, participant, intent) → serialized events. Intent-only over the network (no client
    # `plan=`, D-37). None → the dry-run endpoint returns 501.
    preview_beat: Callable[[str, str, str], Awaitable[list[dict[str, Any]]]] | None = None
    # Runtime token management (docs/18 B10, D-39): mint/revoke durable session tokens + the admin
    # check, behind the same resolve_participant choke point. None → the token endpoints return 501.
    mint_token: Callable[[str, str], Awaitable[str]] | None = None  # (participant, campaign)→token
    revoke_token: Callable[[str], Awaitable[bool]] | None = None  # (plaintext token) → revoked?
    # (participant, campaign) → how many live runtime tokens were revoked
    revoke_participant: Callable[[str, str], Awaitable[int]] | None = None
    # a removal's campaigns: drop their cached minted tokens (D-99) → how many
    forget_campaigns: Callable[[set[str]], int] | None = None
    list_tokens: Callable[[str], Awaitable[list[TokenInfo]]] | None = None  # campaign → metadata
    is_admin: Callable[[str], bool] | None = None  # (token) → operator tier (may act for others)?
    token_campaign: Callable[[str], str | None] | None = None  # minted token → its campaign (scope)
    hydrate_tokens: Callable[[], Awaitable[None]] | None = None  # load durable tokens at startup
    # The bound ruleset registry (BE-10): id@version + sheet shape of each built-in. A pure
    # composition-root lookup (not store-backed), so it's wired here rather than on the store. None
    # → `GET /rulesets` returns 501.
    list_rulesets: Callable[[], list[dict[str, Any]]] | None = None
    # AI world-authoring stages (BE-7): both wrap the process-bound ProviderRouter, so they're
    # provider-shaped (not store-backed) and make LIVE, uncapped LLM calls → operator-only (D-44).
    # `backfill` previews a thin pack's AI gap-fill (augmented pack + human-readable additions);
    # `probe` returns the model-capability report. None (no provider wired) → the endpoints 501.
    backfill: Callable[[WorldPack], Awaitable[tuple[WorldPack, list[str]]]] | None = None
    probe: Callable[[WorldManifest, int], Awaitable[ProbeReport]] | None = None
    # pack import + history seeding (docs/09): one core path with `uro world create|seed`
    import_pack: Callable[[WorldPack, bool], Awaitable[PackImport]] | None = None
    seed_world: Callable[[World, WorldPack | None, int], Awaitable[SeedResult]] | None = None
    # Model-connection registry slice 3/4 (D-47): discover a connection's models (live), probe a
    # connection (a 1-token call), and rebuild the instance router from the registry without a
    # restart. All do provider/live work, so they're composed here (not store-backed). None → 501.
    refresh_models: Callable[[str], Awaitable[list[dict[str, str]]]] | None = None
    # D-113: answer a choice left on a participant's own character → their CharacterView dump;
    # raises CharSpecError (refused), ValueError (changed meanwhile) or KeyError (no character)
    answer_choice: Callable[[str, str, str, dict[str, Any]], Awaitable[dict[str, Any]]] | None = (
        None
    )
    # D-112: the fight on a campaign waiting on a player's choice, or None
    fight_status: Callable[[str, str | None], Awaitable[dict[str, Any] | None]] | None = None
    # D-114: end a fight without deciding it → the encounter id, or None when there was none
    abandon_fight: Callable[[str, str | None], Awaitable[str | None]] | None = None
    # D-112: propose a character build from a description through the bound model:
    # (branch_id, campaign_id or None, ruleset or None, ruleset_config or None, description)
    propose_character: (
        Callable[
            [str, str | None, str | None, dict[str, Any] | None, str], Awaitable[dict[str, Any]]
        ]
        | None
    ) = None
    # (connection id, model, reasoning effort or None)
    test_connection: Callable[[str, str, str | None], Awaitable[dict[str, Any]]] | None = None
    reload_router: Callable[[], Awaitable[dict[str, Any]]] | None = None
    # Codex (ChatGPT-subscription) OAuth device flow (D-47): `start` mints a device code to display;
    # `poll` completes the login (token exchange → a codex credential + connection). None → 501.
    codex_start: Callable[[str], Awaitable[dict[str, Any]]] | None = None
    codex_poll: Callable[[str], Awaitable[dict[str, Any]]] | None = None


def engine_deps(
    store: EngineStore,
    engine: Engine,
    tokens: dict[str, str],
    admin_tokens: set[str] | None = None,
    *,
    router: ProviderRouter | None = None,
) -> ServerDeps:
    """Production wiring: a connected store + Engine behind the transport port. `tokens` maps a
    bearer token to a participant_id (docs/08 token mode) — ordinary PLAYER credentials; the
    `admin_tokens` subset is the OPERATOR tier (may act for others, D-39 review). Runtime player
    tokens live in a durable, campaign-scoped `TokenRegistry` over the same resolve choke point."""
    registry = TokenRegistry(store, tokens, admin_tokens)

    async def campaign_exists(campaign_id: str) -> bool:
        return (await store.get_campaign(campaign_id)) is not None

    # One server hosts campaigns of every ruleset (D-30): a campaign plays under the ruleset it
    # pinned, like `uro play`. The process's own engine serves its ruleset and unpinned campaigns;
    # any other ruleset gets a sibling engine, built once, sharing the router (a reload reaches it)
    # and the per-branch react locks (D-34: one branch, one lock, whichever engine runs the pass).
    # A world's settings (`[ruleset.config]`, D-62) are part of the key: two Uro Pool worlds with
    # different settings play different rules.
    siblings: dict[tuple[str, str, str], Engine] = {}

    async def engine_for(campaign: Campaign) -> Engine:
        from uro_core.rulesets.registry import campaign_pin

        return engine_for_pin(await campaign_pin(store, campaign), campaign.campaign_id)

    async def engine_for_branch(branch_id: str) -> Engine:
        """The engine for the game a branch plays — a time-skip with no campaign (a fork): its
        story's own pin when it chose one (D-112 review), else its world's."""
        from uro_core.rulesets.registry import branch_pin

        return engine_for_pin(await branch_pin(store, branch_id), f"branch {branch_id}")

    async def time_engine(pick: Callable[[], Awaitable[Engine]], where: str) -> Engine:
        """The engine a time-skip runs on. A world whose ruleset this server can't build still gets
        its time-skip (and agendas): it runs on the process engine, whose downtime touches only its
        own ruleset's sheets — so the missing ruleset's sheets simply don't rest (review)."""
        try:
            return await pick()
        except (KeyError, ValueError) as exc:
            logger.warning(
                "time-skip on %s without its ruleset (%s): no downtime rules", where, exc
            )
            return engine

    def engine_for_pin(pin: RulesetPin, who: str) -> Engine:
        from uro_core.rulesets.registry import resolve

        if (not pin.id or pin.id == engine.ruleset_id) and not pin.config:
            # the process's own ruleset with default settings — or no ruleset named anywhere (a
            # legacy campaign), which plays this server's default (`uro serve --ruleset`)
            return engine
        key = (pin.id, pin.version, json.dumps(pin.config, sort_keys=True))
        if key not in siblings:
            try:
                ruleset = resolve(pin.id, pin.version, pin.config)
            except KeyError as exc:  # pinned to a ruleset this build doesn't have
                raise ValueError(
                    f"{who} is bound to ruleset {pin.id!r}, which this server doesn't have"
                ) from exc
            siblings[key] = engine.with_ruleset(ruleset)
        return siblings[key]

    last_commits: dict[str, str] = {}
    announced = _Announced()
    # calls made OUTSIDE the engine (backfill, probe) through its router are metered too (D-66)
    if engine.router.recorder is None:  # (a bare test double records nothing, like the Engine)
        engine.router.recorder = getattr(store, "record_llm_call", None)

    async def run_beat(
        campaign_id: str,
        participant: str,
        text: str,
        action: dict[str, Any] | None = None,
        modifiers: dict[str, Any] | None = None,
    ) -> AsyncIterator[str | BeatResult | BeatMechanics]:
        campaign = await store.get_campaign(campaign_id)
        if campaign is None:
            return
        playing = await engine_for(campaign)

        def committed(commit_id: str) -> None:
            last_commits[campaign_id] = commit_id
            announced.add(commit_id, campaign_id)  # beat_committed will tell this campaign

        results: list[BeatResult] = []
        async for chunk in rules_first(  # the roll reaches the table before the story (D-148)
            lambda told: playing.run_beat_stream(
                campaign,
                participant,
                text,
                on_commit=committed,
                mark_narrated=True,
                on_result=results.append,
                on_mechanics=told,
                action=_turn_choice(action),
                modifiers=modifiers,
            )
        ):
            yield chunk
        if results:  # the beat committed: its result goes last (D-98)
            yield results[0]

    async def report_outcome(campaign_id: str, bundle_json: dict[str, Any]) -> dict[str, Any]:
        from uro_core.chronicler import OutcomeBundle, distill_outcome_with_receipt

        campaign = await store.get_campaign(campaign_id)
        if campaign is None:
            raise HTTPException(status_code=404, detail="no such campaign")
        bundle = OutcomeBundle.model_validate(bundle_json)
        result = await distill_outcome_with_receipt(store, campaign.branch_id, bundle)
        # Commit + react in ONE call (B1, docs/18): an EXTERNAL death is the war-story premise —
        # combat is non-lethal, so the Chronicler is the only runtime ActorDied source, and a pack
        # rule triggering on ActorDied must fire here too, not only on the run_beat path. Using
        # append_and_react (not a hand-rolled append_beat + react) is exactly what B1 landed for —
        # authored-commit callers shouldn't re-implement the react step. react() is
        # exception-isolated, so the outcome beat is durable even if a rule raises.
        commit_id = None
        if result.events:  # an outcome that came to nothing commits nothing (D-140)
            commit = await engine.append_and_react(campaign, result.events)
            commit_id = commit.commit_id
            announced.add(commit_id, campaign_id)  # outcome_recorded tells this campaign
        # The per-ref receipt (docs/18 B6) tells the reporting game what was applied/downgraded/
        # dropped and why — otherwise a Chronicler consumer couldn't see the D-32 downgrades.
        return {
            "committed_events": len(result.events),
            "commit_id": commit_id,
            "receipt": [r.model_dump() for r in result.receipt],
        }

    async def advance_time(campaign_id: str, days: int, downtime: bool = True) -> dict[str, Any]:
        campaign = await store.get_campaign(campaign_id)
        if campaign is None:
            raise HTTPException(status_code=404, detail="no such campaign")
        playing = await time_engine(lambda: engine_for(campaign), f"campaign {campaign_id}")
        if downtime:
            # time-skip, then the ruleset's downtime (D-63) and the world's agendas (D-33), under
            # the campaign's own ruleset and settings
            await playing.agenda_tick(campaign.branch_id, days)
        else:  # time passes in play (D-80): the world's rules and agendas, no rest, no header
            await playing.pass_time(campaign, days, reason="operator")
        world_day = await store.current_world_time(campaign.branch_id)
        return {"branch_id": campaign.branch_id, "world_day": world_day}

    async def set_thread_state(campaign_id: str, thread_id: str, state: str) -> dict[str, Any]:
        campaign = await store.get_campaign(campaign_id)
        if campaign is None:
            raise HTTPException(status_code=404, detail="no such campaign")
        # its own ruleset's engine; a world whose ruleset this server can't build still moves its
        # plots (the world's rules need no ruleset), like a time-skip (review)
        playing = await time_engine(lambda: engine_for(campaign), f"campaign {campaign_id}")
        try:
            commit = await playing.set_thread_state(campaign, thread_id, state)
        except KeyError as exc:
            raise HTTPException(status_code=404, detail="no such thread") from exc
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=_why(exc)) from exc
        return {"commit_id": commit.commit_id, "thread_id": thread_id, "state": state}

    async def advance_branch_time(branch_id: str, days: int) -> int:
        # BE-2 fork `--time-skip-days`: the same helper the CLI `uro branch fork` uses — agenda_tick
        # advances in-fiction time AND fires the world's downtime agenda rules (D-33), no LLM. A
        # rule-less world → a plain time-skip. Returns the new in-fiction day.
        playing = await time_engine(lambda: engine_for_branch(branch_id), f"branch {branch_id}")
        await playing.agenda_tick(branch_id, days, reason=FORK_TIME_SKIP)
        return await store.current_world_time(branch_id)

    async def preview_beat(campaign_id: str, participant: str, intent: str) -> list[dict[str, Any]]:
        # BE-5 dry-run: run the full pipeline (plan→narrate→extract) and return the would-be events,
        # committing NOTHING. Intent-only (no `plan=`, D-37 — a network plan would need the D-32
        # ceiling; this path never accepts one). Plays under the campaign's ruleset, like run_beat.
        campaign = await store.get_campaign(campaign_id)
        if campaign is None:
            raise HTTPException(status_code=404, detail="no such campaign")
        events = await (await engine_for(campaign)).preview_beat(campaign, participant, intent)
        return [e.model_dump() for e in events]

    def list_rulesets() -> list[dict[str, Any]]:
        # The registry is a COMPOSITION concern (it knows the concrete built-ins) — resolving it
        # here keeps app.py's request handlers from importing concrete rulesets. id@version + the
        # sheet shape a Ruleset viewer needs (BE-10; docs/06, D-30).
        from uro_core.rulesets import registry as ruleset_registry

        out: list[dict[str, Any]] = []
        for rid in ruleset_registry.available():
            try:  # one plugin's fault (e.g. a setting with no default) must not 500 the listing
                from uro_core.characters import ruleset_info

                entry = ruleset_info(ruleset_registry.resolve(rid))  # + spec_schema (D-112)
            except Exception as exc:
                entry = {"id": rid, "error": f"can't list with default settings: {exc}"}
            out.append(entry)
        return out

    # BE-7: the AI world-authoring stages bind the SAME process router the Engine holds (serve
    # builds it once, main.py) — one provider per process, exactly like run_beat. Wired only when a
    # router is supplied; a transport-only deployment leaves them None → the endpoints 501.
    # They read the ENGINE's router at call time, not the one passed in: `POST /providers/reload`
    # rebinds the engine, and a captured router would keep serving the old connections.
    backfill: Callable[[WorldPack], Awaitable[tuple[WorldPack, list[str]]]] | None = None
    probe: Callable[[WorldManifest, int], Awaitable[ProbeReport]] | None = None
    if router is not None:

        async def backfill(
            pack: WorldPack, only: frozenset[str] | None = None
        ) -> tuple[WorldPack, list[str]]:
            from uro_core.worldpack.backfill import backfill_gaps

            # graded as /worlds/validate grades it (generate_population, D-81)
            makes_people = (await store.get_extraction_policy()).extract_actors
            return await backfill_gaps(
                pack, engine.router, play_creates_actors=makes_people, only=only
            )

        async def probe(manifest: WorldManifest, tries: int) -> ProbeReport:
            from uro_core.engines.probe import run_probes

            return await run_probes(manifest, engine.router, tries=tries)

    async def import_pack(pack: WorldPack, with_backfill: bool) -> PackImport:
        from uro_core.worldpack.create import import_pack as _import_pack

        if with_backfill and router is None:  # a transport-only deployment has no provider
            raise NotImplementedError("backfill not enabled (no provider wired)")
        backfill_router = engine.router if with_backfill else None
        return await _import_pack(store, pack, backfill_router=backfill_router)

    async def seed_world(world: World, pack: WorldPack | None, seed: int) -> SeedResult:
        from uro_core.worldpack.create import seed_world as _seed_world

        return await _seed_world(store, world, pack, seed)

    async def answer_choice(
        campaign_id: str, participant: str, choice_id: str, answer: dict[str, Any]
    ) -> dict[str, Any]:
        from uro_core.characters import answer_character_choice

        campaign = await store.get_campaign(campaign_id)
        if campaign is None:
            raise KeyError("no such campaign")
        playing = await engine_for(campaign)
        view = await answer_character_choice(
            store, campaign, participant, choice_id, answer, on_days=playing.rest
        )
        return view.model_dump()

    async def award(campaign_id: str, participant: str, data: dict[str, Any]) -> dict[str, Any]:
        from uro_core.characters import award_character

        campaign = await store.get_campaign(campaign_id)
        if campaign is None:
            raise KeyError("no such campaign")
        return (await award_character(store, campaign, participant, data)).model_dump()

    async def fight_status(campaign_id: str, participant: str | None) -> dict[str, Any] | None:
        campaign = await store.get_campaign(campaign_id)
        if campaign is None:
            raise KeyError(campaign_id)
        wait = await (await engine_for(campaign)).fight_status(campaign, participant)
        return wait.model_dump() if wait is not None else None

    async def abandon_fight(campaign_id: str, participant: str | None) -> str | None:
        campaign = await store.get_campaign(campaign_id)
        if campaign is None:
            raise KeyError(campaign_id)
        return await (await engine_for(campaign)).abandon_fight(campaign, participant)

    async def propose_character(
        branch_id: str,
        campaign_id: str | None,
        ruleset_id: str | None,
        ruleset_config: dict[str, Any] | None,
        description: str,
    ) -> dict[str, Any]:
        from uro_core.characters import propose_character as _propose

        campaign = await store.get_campaign(campaign_id) if campaign_id else None
        proposal = await _propose(
            store,
            engine.router,
            branch_id=branch_id,
            description=description,
            campaign=campaign,
            ruleset_id=ruleset_id,
            ruleset_config=ruleset_config,
        )
        return proposal.model_dump()

    async def refresh_models(connection_id: str) -> list[dict[str, str]]:
        from uro_core.providers.registry import refresh_connection_models

        return await refresh_connection_models(store, connection_id)

    async def test_connection(
        connection_id: str, model: str, reasoning_effort: str | None
    ) -> dict[str, Any]:
        from uro_core.providers.registry import probe_connection

        return await probe_connection(
            store, connection_id, model, reasoning_effort=reasoning_effort
        )

    async def reload_router() -> dict[str, Any]:
        from uro_core.providers.registry import build_router_from_registry

        try:
            new_router = await build_router_from_registry(store)
        except ValueError as exc:  # incomplete registry (bindings but no default) — don't 500 or
            return {
                "reloaded": False,
                "detail": str(exc),
            }  # rebind; leave the running router intact
        if new_router is None:
            return {"reloaded": False, "detail": "registry has no bindings; router unchanged"}
        new_router.recorder = getattr(store, "record_llm_call", None)  # backfill/probe: metered
        engine.rebind_router(new_router)
        return {"reloaded": True}

    codex_pending = _CodexPendingStore()

    async def codex_start(name: str) -> dict[str, Any]:
        from uro_core.providers.codex_auth import request_device_code

        dc = await request_device_code()
        login_id = codex_pending.put(
            {
                "device_auth_id": dc["device_auth_id"],
                "user_code": dc["user_code"],
                "name": name,
                "expires_at": time.time() + dc["expires_in"],
            }
        )
        return {
            "login_id": login_id,
            "user_code": dc["user_code"],
            "verification_uri": dc["verification_uri"],
            "interval": dc["interval"],
            "expires_in": dc["expires_in"],
        }

    async def codex_poll(login_id: str) -> dict[str, Any]:
        from uro_core.providers.codex_auth import exchange_code, poll_device_auth
        from uro_core.providers.registry import discover_models

        pending = codex_pending.get(login_id)
        if pending is None:
            raise KeyError(login_id)  # unknown or expired → the endpoint maps to 404
        payload = await poll_device_auth(pending["device_auth_id"], pending["user_code"])
        if payload is None:
            return {"status": "pending"}
        # Approved → exchange for tokens and materialize a codex credential + connection (a codex
        # connection has no API key — the OAuth login IS how it comes to exist). The two writes
        # aren't one transaction, so if the connection insert fails, delete the just-created
        # credential rather than leave it orphaned (review).
        tokens = await exchange_code(payload["authorization_code"], payload["code_verifier"])
        cred_id = await store.add_credential(
            provider="codex",
            access_token=tokens["access_token"],
            refresh_token=tokens.get("refresh_token"),
            auth_mode="oauth_device",
        )
        try:
            conn_id = await store.add_connection(
                name=pending["name"], provider="codex", auth_id=cred_id
            )
        except Exception:
            await store.delete_credential(cred_id)  # no orphaned credential
            raise
        models: list[dict[str, str]] = []
        try:  # discovery is best-effort — a connected login shouldn't fail on a models hiccup
            conn = await store.get_connection(conn_id)
            if conn is not None:
                models = await discover_models(conn, tokens["access_token"])
                await store.set_connection_models(conn_id, models)
        except Exception as exc:
            logger.warning("codex model discovery failed post-connect: %s", type(exc).__name__)
        codex_pending.pop(login_id)
        return {
            "status": "connected",
            "connection_id": conn_id,
            "credential_id": cred_id,
            "models": models,
        }

    return ServerDeps(
        resolve_participant=registry.resolve,
        campaign_exists=campaign_exists,
        run_beat=run_beat,
        report_outcome=report_outcome,
        last_commit=last_commits.get,
        announced=announced,
        store=store,
        advance_time=advance_time,
        set_thread_state=set_thread_state,
        advance_branch_time=advance_branch_time,
        preview_beat=preview_beat,
        mint_token=registry.mint,
        revoke_token=registry.revoke,
        revoke_participant=registry.revoke_participant,
        forget_campaigns=registry.forget_campaigns,
        list_tokens=registry.list_tokens,
        is_admin=registry.is_admin,
        token_campaign=registry.campaign_of,
        hydrate_tokens=registry.hydrate,
        list_rulesets=list_rulesets,
        backfill=backfill,
        probe=probe,
        import_pack=import_pack,
        seed_world=seed_world,
        refresh_models=refresh_models,
        propose_character=propose_character,
        fight_status=fight_status,
        abandon_fight=abandon_fight,
        answer_choice=answer_choice,
        award=award,
        test_connection=test_connection,
        reload_router=reload_router,
        codex_start=codex_start,
        codex_poll=codex_poll,
    )


def create_app(
    deps: ServerDeps,
    *,
    arbiter: TurnArbiter | None = None,
    cors_origins: list[str] | None = None,
    commit_feed: CommitFeed | None = None,
    startup: Callable[[], Awaitable[None]] | None = None,
    shutdown: Callable[[], Awaitable[None]] | None = None,
) -> FastAPI:
    """The server app. `startup`/`shutdown` run at the start and end of its lifespan: `uro serve`
    opens and closes its store there, on uvicorn's own loop. FastAPI skips `on_event` hooks on an
    app that has a `lifespan`, so this one runs any an embedder attaches itself (as v0.7's `uro
    serve` did), after `startup` and before `shutdown`."""

    @contextlib.asynccontextmanager
    async def lifespan(served: FastAPI) -> AsyncIterator[None]:
        """`startup`, any `on_event("startup")` hooks, then the live commit feed (D-67) when one is
        configured; torn down in reverse. `shutdown` always runs — after a failed startup, and
        even if closing the feed fails (NATS mid-reconnect) — so the store is never left open."""
        task: asyncio.Task[None] | None = None
        try:
            if startup is not None:
                await startup()
            for hook in getattr(served.router, "on_startup", []):
                await _call(hook)
            if commit_feed is not None:
                await commit_feed.connect()
                task = asyncio.create_task(consume_commits(commit_feed))
            yield
        finally:
            try:
                if task is not None:
                    task.cancel()
                    with contextlib.suppress(asyncio.CancelledError):
                        await task
                if commit_feed is not None:
                    try:
                        await commit_feed.close()
                    except Exception as exc:
                        logger.warning("closing the live commit feed failed: %s", exc)
                for hook in getattr(served.router, "on_shutdown", []):
                    await _call(hook)
            finally:
                if shutdown is not None:
                    await shutdown()

    from uro_server import __version__

    app = FastAPI(title="Uro Engine server", version=__version__, lifespan=lifespan)
    app.router.route_class = _StrictRoute
    app.add_exception_handler(StarletteHTTPException, _refusal)
    app.add_exception_handler(RequestValidationError, _refusal)
    hub = SessionHub()
    arb = arbiter or SoloArbiter()
    campaign_branches: dict[str, str | None] = {}  # campaign → branch (never changes), cached

    async def branch_of(campaign_id: str) -> str | None:
        if campaign_id not in campaign_branches and deps.store is not None:
            campaign = await deps.store.get_campaign(campaign_id)
            campaign_branches[campaign_id] = campaign.branch_id if campaign else None
        return campaign_branches.get(campaign_id)

    async def push_commit(message: OutboxMessage) -> None:
        """Tell every live campaign on a commit's branch about it, once (D-67). The feed message
        is only a NOTIFICATION: the commit must be one this database made (its outbox row), its
        branch comes from that row, and the frame is built from the stored events — so a forged
        or mislabelled message on NATS pushes nothing (review)."""
        store = deps.store
        if store is None:
            return
        where = await store.outbox_commit(message.commit_id)
        if where is None:
            logger.warning("ignoring a live commit this database never made: %s", message.commit_id)
            return
        world_id, branch_id = where
        targets = [
            c
            for c in hub.campaigns()
            if await branch_of(c) == branch_id and not deps.announced.told(message.commit_id, c)
        ]
        if not targets:
            return
        commit = await store.commit_detail(world_id, message.commit_id)
        if commit is None:
            return
        frame = _commit_frame(commit, branch_id)
        for campaign_id in targets:
            deps.announced.add(message.commit_id, campaign_id)
            await hub.publish(campaign_id, frame)

    async def consume_commits(feed: CommitFeed) -> None:
        """Run the feed for the server's lifetime: one bad commit never stops it, and a feed that
        ends or fails is reconnected with backoff (a NATS outage, review)."""
        backoff = _FEED_RETRY_S
        while True:
            try:
                async for message in feed:
                    backoff = _FEED_RETRY_S
                    try:
                        await push_commit(message)
                    except Exception as exc:
                        logger.warning("couldn't push commit %s: %s", message.commit_id, exc)
                logger.warning("live commit feed ended; reconnecting")
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                logger.warning("live commit feed failed (%s); reconnecting", exc)
            await asyncio.sleep(backoff)
            backoff = min(backoff * 2, 30.0)
            try:
                await feed.close()
                await feed.connect()
            except Exception as exc:
                logger.warning("live commit feed reconnect failed: %s", exc)

    # Every open play socket with the token it authenticated with, so a revoke can CLOSE the
    # revoked player's sockets at once: an idle socket would otherwise keep reading every broadcast
    # and keep its seat in the turn ring (stalling a party) until its next message.
    # (token, socket, campaign): a deleted campaign's sockets are closed too (D-99).
    live_sockets: set[tuple[str, WebSocket, str]] = set()

    async def _close_revoked_sockets() -> int:
        """Close every live socket whose token no longer resolves (code 4401). Its handler's
        `finally` then leaves the turn ring and the hub, exactly like a disconnect."""
        closed = 0
        for entry in list(live_sockets):
            token, ws, _ = entry
            if deps.resolve_participant(token) is None:
                live_sockets.discard(entry)
                with contextlib.suppress(Exception):  # already closing: nothing left to do
                    await ws.close(code=4401)
                closed += 1
        return closed

    async def _close_campaign_sockets(campaign_ids: set[str]) -> None:
        """After a removal (D-99): forget the campaigns' cached minted tokens, so they stop
        authenticating at once, and close every live socket on them (code 4404, as for an unknown
        campaign)."""
        if deps.forget_campaigns is not None:
            deps.forget_campaigns(campaign_ids)
        for entry in list(live_sockets):
            if entry[2] in campaign_ids:
                live_sockets.discard(entry)
                with contextlib.suppress(Exception):
                    await entry[1].close(code=4404)

    # A browser SPA (a web console) lives on a DIFFERENT origin than the server, so without CORS the
    # browser blocks every cross-origin call (the request never reaches here — it fails preflight /
    # is dropped client-side). Off by default (the CLI/embed paths don't need it, and a permissive
    # default would be an unsafe surprise); a deployment opts in per allowed origin via
    # `uro serve --cors-origin`. `*` is honored for pure dev (allow-any), but then credentials are
    # disabled per the CORS spec (a wildcard origin cannot carry credentials). Tokens ride the
    # Authorization header (not cookies) today, so `allow_credentials` matters only for a future
    # cookie/BFF deployment (docs/05-bff-design.md) — hence the explicit-origins path keeps it on.
    if cors_origins:
        wildcard = "*" in cors_origins
        app.add_middleware(
            CORSMiddleware,
            allow_origins=["*"] if wildcard else cors_origins,
            allow_credentials=not wildcard,
            allow_methods=["*"],
            allow_headers=["*"],
        )

    @app.middleware("http")
    async def _cap_pack_uploads(request: Request, call_next: Any) -> Any:
        """Best-effort early reject of an over-cap multipart pack upload by Content-Length, BEFORE
        FastAPI spools the body (BE-7 hardening). This is a fast-path only, NOT the real bound: a
        chunked or Content-Length-absent upload bypasses it and is still spooled, then caught by the
        post-parse compressed cap (`_MAX_PACK_BYTES`) and the decompressed zip-bomb cap
        (`_MAX_UNCOMPRESSED_BYTES` in `_safe_extract_pack`) — those two are the actual guarantees.
        Scoped to the pack routes; `/worlds/import` (a large JSON bundle) is untouched. In
        production a reverse proxy should also cap the request body."""
        if request.method == "POST" and _is_pack_upload(request.url.path):
            cl = request.headers.get("content-length")
            if cl is not None and cl.isdigit() and int(cl) > _MAX_PACK_BYTES:
                # (a middleware's exception reaches no handler: the same answer, made here)
                return await _refusal(
                    request, HTTPException(status_code=413, detail="pack archive too large")
                )
        return await call_next(request)

    @app.get("/healthz", **_out(S.Status))
    async def healthz() -> dict[str, str]:
        return {"status": "ok"}

    @app.get("/version", **_out(S.Versions))
    async def server_version(request: Request) -> dict[str, str]:
        """The server's package versions — what a client is talking to. Any-authed: the
        unauthenticated `/healthz` stays a bare liveness probe that advertises nothing."""
        _auth(request)
        import uro_core

        import uro_server

        return {"uro-server": uro_server.__version__, "uro-core": uro_core.__version__}

    async def _call_scope(request: Request) -> tuple[str | None, str | None, list[str] | None]:
        """`?stage=`, `?world=`, `?campaign=` → (stage, world_id, branch_ids). A campaign's calls
        are those on its branch (D-66). An unknown world or campaign is a 404."""
        store = _mgmt()
        stage = request.query_params.get("stage") or None
        world_id = request.query_params.get("world") or None
        if world_id is not None and await store.get_world(world_id) is None:
            raise HTTPException(status_code=404, detail="no such world")
        branch_ids: list[str] | None = None
        campaign_id = request.query_params.get("campaign")
        if campaign_id:
            campaign = await store.get_campaign(campaign_id)
            if campaign is None:
                raise HTTPException(status_code=404, detail="no such campaign")
            branch_ids = [campaign.branch_id]
        return stage, world_id, branch_ids

    @app.get("/usage", **_out(S.Usage))
    async def usage(request: Request) -> dict[str, Any]:
        """LLM-call telemetry aggregated by stage (BE-10, docs/07). OPERATOR-only (D-44): it reveals
        model/token/latency cost. The engine EXPOSES metering — it never bills/caps.
        `?stage=` scopes to one engine role; `?world=` / `?campaign=` to the calls that served it
        (D-66; calls metered before 0.7 carry no world and appear only in the unfiltered total)."""
        _require_operator(request)
        stage, world_id, branch_ids = await _call_scope(request)
        rows = await _mgmt().usage_by_stage(stage, world_id=world_id, branch_ids=branch_ids)
        total_calls = sum(int(r["calls"]) for r in rows)
        return {"stage": stage, "total_calls": total_calls, "by_stage": rows}

    @app.get("/llm-calls", **_out(S.LLMCalls))
    async def llm_calls(request: Request) -> dict[str, Any]:
        """The most recent metered calls, newest first (`?stage=&world=&campaign=&limit=`, default
        20), each structured call with its full stored response (D-66) — what the extractor or
        planner actually returned. OPERATOR-only (D-45): a response holds omniscient state
        (claim truth values, hidden beliefs) and the cost data /usage guards."""
        _require_operator(request)
        stage, world_id, branch_ids = await _call_scope(request)
        limit = _parse_limit(request, 20)
        calls = await _mgmt().recent_llm_calls(
            stage=stage, world_id=world_id, branch_ids=branch_ids, limit=min(limit, 200)
        )
        return {"calls": [{**c, "created_at": c["created_at"].isoformat()} for c in calls]}

    @app.get("/rulesets", **_out(S.Rulesets))
    async def rulesets(request: Request) -> dict[str, Any]:
        """The bound ruleset registry (BE-10, docs/06): each built-in's `id`, `version`, and sheet
        shape — what a Ruleset viewer needs. A plain any-authed read (public capability info, no
        world state). 501 if the deployment wired transport-only deps."""
        _auth(request)
        if deps.list_rulesets is None:
            raise HTTPException(status_code=501, detail="ruleset registry not enabled")
        from uro_core.rulesets import registry

        # installed plugins that can't be used, with the reason (D-65) — never silently missing
        return {"rulesets": deps.list_rulesets(), "unusable": registry.broken()}

    def _catalogue(request: Request, rid: str, kind: str = "", entry: str = "") -> dict[str, Any]:
        """A ruleset's own words (D-158). A kind it marks `secret` is an operator's to read."""
        _auth(request)
        from uro_core.rulesets import registry
        from uro_core.rulesets.base import catalogue

        try:
            ruleset = registry.resolve(rid)
        except (KeyError, ValueError) as exc:
            raise HTTPException(status_code=404, detail=_why(exc)) from exc
        kinds = (catalogue(ruleset) or {}).get("kinds", [])
        known = next((k for k in kinds if k["kind"] == kind), None)
        if kind and known and known.get("secret"):
            _require_operator(request)
        got = catalogue(ruleset, kind, entry) if known or not kind else None
        if kind and got is None:
            raise HTTPException(status_code=404, detail="these rules have no such entry")
        out = {"ruleset": rid, "credits": str(getattr(ruleset, "credits", "") or "")}
        if not kind:
            return out | {"kinds": kinds}
        assert got is not None
        return out | ({"entry": got} if entry else {"entries": got["entries"]})

    @app.get("/rulesets/{ruleset_id}/catalogue", **_out(S.CatalogueOut))
    async def ruleset_catalogue(ruleset_id: str, request: Request) -> dict[str, Any]:
        """The kinds of things a ruleset can be asked about (D-158): spells, items, conditions.
        `credits` is the line to show with its words. Empty for a ruleset that keeps none."""
        return _catalogue(request, ruleset_id)

    @app.get("/rulesets/{ruleset_id}/catalogue/{kind}", **_out(S.CatalogueOut))
    async def ruleset_entries(ruleset_id: str, kind: str, request: Request) -> dict[str, Any]:
        """Every entry of one kind, in a line each. A `secret` kind is operator-only."""
        return _catalogue(request, ruleset_id, kind)

    @app.get("/rulesets/{ruleset_id}/catalogue/{kind}/{entry}", **_out(S.CatalogueOut))
    async def ruleset_entry(
        ruleset_id: str, kind: str, entry: str, request: Request
    ) -> dict[str, Any]:
        """One entry whole, as the rules have it. A `secret` kind is operator-only."""
        return _catalogue(request, ruleset_id, kind, entry)

    @app.post("/rulesets/describe", **_out(S.RulesetInfo))
    async def describe_ruleset(
        request: Request,
        body: dict[str, Any] = Body(...),  # noqa: B008
    ) -> dict[str, Any]:
        """One ruleset as it stands under given settings (D-114): its sheet, spec and settings
        schemas and the checks it offers. `GET /rulesets` lists each under its defaults, which
        says nothing of a game that lives in its settings. `{ruleset, ruleset_config?}`; settings
        the ruleset refuses are a 400 with its reasons. Any-authed; nothing is saved."""
        _auth(request)
        rid, config = _game_fields(body)
        if rid is None:
            raise HTTPException(status_code=400, detail="ruleset must be a ruleset id")
        from uro_core.characters import ruleset_info
        from uro_core.rulesets import registry

        try:
            return ruleset_info(registry.resolve(rid, "", config))
        except KeyError as exc:
            raise HTTPException(status_code=404, detail=_why(exc)) from exc
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=_why(exc)) from exc

    # --- Model-connection registry (D-47, docs/20 — slice 2). The instance-level LLM provider
    # registry over HTTP, so any client configures it (uro-cli edits the DB directly).
    # ALL endpoints are OPERATOR-only (D-44 — provider config is a cost/structural concern), and no
    # read ever returns a secret (list_credentials is metadata; the plaintext leaves only via the
    # wiring layer's get_secret at serve startup). A credential's key arrives as plaintext over the
    # (operator-only, TLS-in-prod) wire and is encrypted at rest under URO_SECRET_KEY.

    @app.get("/providers", **_out(S.Providers))
    async def list_providers(request: Request) -> dict[str, Any]:
        """The full registry snapshot — connections, role bindings, and credential METADATA (never
        secrets). Operator-only (D-47)."""
        _require_operator(request)
        store = _mgmt()
        return {
            "connections": [c.model_dump() for c in await store.list_connections()],
            "roles": [b.model_dump() for b in await store.list_role_bindings()],
            "credentials": [c.model_dump() for c in await store.list_credentials()],
        }

    @app.post("/providers", **_out(S.Created))
    async def create_provider(request: Request, body: dict[str, Any] = Body(...)) -> dict[str, Any]:  # noqa: B008
        """Register a model connection. Optional `auth_id` links an existing credential (validated).
        Operator-only."""
        _require_operator(request)
        store = _mgmt()
        auth_id = body.get("auth_id")
        if auth_id is not None and all(c.id != auth_id for c in await store.list_credentials()):
            raise HTTPException(status_code=400, detail=f"no such credential: {auth_id}")
        from uro_core.providers.registry import check_cli_command

        provider, base_url = str(_require(body, "provider")), body.get("base_url") or None
        try:
            check_cli_command(provider, base_url)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=_why(exc)) from exc
        cid = await store.add_connection(
            name=str(_require(body, "name")),
            provider=provider,
            base_url=base_url,
            auth_id=auth_id,
        )
        return {"id": cid}

    @app.patch("/providers/{connection_id}", **_out(S.Updated))
    async def update_provider(
        connection_id: str,
        request: Request,
        body: dict[str, Any] = Body(...),  # noqa: B008
    ) -> dict[str, Any]:
        """Enable/disable a connection (`{is_enabled: bool}`) and/or relink it to another credential
        (`{auth_id: id}`, or `null` to unlink). Operator-only. A running server picks the change up
        on `POST /providers/reload`."""
        _require_operator(request)
        if "is_enabled" not in body and "auth_id" not in body:
            raise HTTPException(status_code=400, detail="nothing to update (is_enabled, auth_id)")
        enabled, auth_id = body.get("is_enabled"), body.get("auth_id")
        if "is_enabled" in body and not isinstance(enabled, bool):  # bool("false") is True
            raise HTTPException(status_code=400, detail="is_enabled must be true or false")
        if auth_id is not None and not isinstance(auth_id, str):
            raise HTTPException(status_code=400, detail="auth_id must be a credential id or null")
        store = _mgmt()
        if await store.get_connection(connection_id) is None:
            raise HTTPException(status_code=404, detail="no such connection")
        if "auth_id" in body:
            try:
                await store.set_connection_credential(connection_id, auth_id)
            except ValueError as exc:
                raise HTTPException(status_code=400, detail=_why(exc)) from exc
        if isinstance(enabled, bool):
            await store.set_connection_enabled(connection_id, enabled)
        return {"updated": True}

    @app.delete("/providers/{connection_id}", **_out(S.Deleted))
    async def delete_provider(request: Request, connection_id: str) -> dict[str, Any]:
        """Delete a connection (its role bindings cascade → those roles fall back to `default`).
        Operator-only."""
        _require_operator(request)
        return {"deleted": await _mgmt().delete_connection(connection_id)}

    @app.post("/providers/credentials", **_out(S.Created))
    async def create_credential(
        request: Request,
        body: dict[str, Any] = Body(...),  # noqa: B008
    ) -> dict[str, Any]:
        """Store a provider credential — the `access_token` arrives as PLAINTEXT and is encrypted
        at rest (URO_SECRET_KEY). Operator-only; 501 if the server has no KEK configured."""
        _require_operator(request)
        try:
            cred_id = await _mgmt().add_credential(
                provider=str(_require(body, "provider")),
                access_token=body.get("access_token"),
                refresh_token=body.get("refresh_token"),
                auth_mode=str(body.get("auth_mode") or "api_key"),
            )
        except SecretsUnavailable as exc:  # no/invalid URO_SECRET_KEY → credential storage disabled
            raise HTTPException(status_code=501, detail=_why(exc)) from exc
        except ValueError as exc:  # a control char (CR/LF) in the key → clean 400 at ingestion
            raise HTTPException(status_code=400, detail=_why(exc)) from exc
        return {"id": cred_id}

    @app.patch("/providers/credentials/{credential_id}", **_out(S.Rotated))
    async def rotate_credential(
        credential_id: str,
        request: Request,
        body: dict[str, Any] = Body(...),  # noqa: B008
    ) -> dict[str, Any]:
        """Replace a credential's key in place (`{access_token, refresh_token?}`, plaintext in,
        encrypted at rest): every connection linked to it uses the new key, so no connection or
        role binding is rebuilt. Operator-only; a running server uses it after
        `POST /providers/reload`."""
        _require_operator(request)
        token = body.get("access_token")
        if not isinstance(token, str) or not token.strip():
            raise HTTPException(status_code=400, detail="access_token must be a non-empty string")
        refresh = body.get("refresh_token")
        if refresh is not None and not isinstance(refresh, str):
            raise HTTPException(status_code=400, detail="refresh_token must be a string")
        cred = next((c for c in await _mgmt().list_credentials() if c.id == credential_id), None)
        if cred is None:
            raise HTTPException(status_code=404, detail="no such credential")
        if cred.auth_mode != "api_key" and not refresh:
            # The stored refresh token belongs to the OLD grant: the next token refresh would
            # silently restore the old login. Rotate both tokens, or log in again.
            raise HTTPException(
                status_code=400,
                detail="an OAuth credential needs refresh_token too (or log in again)",
            )
        try:
            ok = await _mgmt().update_credential_tokens(
                credential_id, access_token=token, refresh_token=refresh
            )
        except SecretsUnavailable as exc:
            raise HTTPException(status_code=501, detail=_why(exc)) from exc
        except ValueError as exc:  # a control char (CR/LF) in the key
            raise HTTPException(status_code=400, detail=_why(exc)) from exc
        if not ok:
            raise HTTPException(status_code=404, detail="no such credential")
        return {"rotated": True}

    @app.delete("/providers/credentials/{credential_id}", **_out(S.Deleted))
    async def delete_credential(request: Request, credential_id: str) -> dict[str, Any]:
        """Delete a credential; linked connections are UNLINKED (auth_id→NULL), not deleted.
        Operator-only."""
        _require_operator(request)
        return {"deleted": await _mgmt().delete_credential(credential_id)}

    @app.put("/providers/roles/{role}", **_out(S.RoleSet))
    async def set_role(
        role: str,
        request: Request,
        body: dict[str, Any] = Body(...),  # noqa: B008
    ) -> dict[str, Any]:
        """Bind an engine role to a connection+model. `default` backs any unbound role. Operator."""
        _require_operator(request)
        if role not in ROLES:
            raise HTTPException(
                status_code=400, detail=f"unknown role {role!r}; one of {sorted(ROLES)}"
            )
        store = _mgmt()
        connection_id = str(_require(body, "connection_id"))
        conn = await store.get_connection(connection_id)
        if conn is None:
            raise HTTPException(status_code=400, detail=f"no such connection: {connection_id}")
        model = str(_require(body, "model")).strip()
        if not model:  # a non-browser client could send "" → a silently-broken binding (review)
            raise HTTPException(status_code=400, detail="model must not be empty")
        # The embedder role needs an EMBEDDING model (slice 3). Classify by the provider's naming;
        # reject a chat model, but allow "unknown" (an unclassifiable provider — a live `test` is
        # the definitive check) so we never hard-block a valid but unrecognized endpoint.
        if role == "embedder":
            from uro_core.providers.registry import classify_modality

            if classify_modality(conn.provider, model) == "chat":
                raise HTTPException(
                    status_code=400,
                    detail=f"the embedder role needs an embedding model, not {model!r} "
                    f"(a chat model on provider {conn.provider!r})",
                )
        from uro_core.providers.registry import check_reasoning_effort

        try:  # D-71: optional; rebinding without it goes back to the provider's default
            effort = check_reasoning_effort(conn, _effort_field(body))
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=_why(exc)) from exc
        await store.set_role_binding(role, connection_id, model, reasoning_effort=effort)
        return {"role": role, "connection_id": connection_id, "reasoning_effort": effort}

    @app.delete("/providers/roles/{role}", **_out(S.Deleted))
    async def delete_role(request: Request, role: str) -> dict[str, Any]:
        """Remove a role binding (that role falls back to `default`). Operator-only."""
        _require_operator(request)
        return {"deleted": await _mgmt().delete_role_binding(role)}

    @app.post("/providers/{connection_id}/refresh", **_out(S.Models))
    async def refresh_provider(request: Request, connection_id: str) -> dict[str, Any]:
        """Discover the connection's models (a LIVE call to the provider) and cache them with their
        modality (slice 3). Operator-only; 502 on a provider/network failure, 404 if unknown."""
        _require_operator(request)
        if deps.refresh_models is None:
            raise HTTPException(status_code=501, detail="model discovery not enabled")
        try:
            return {"models": await deps.refresh_models(connection_id)}
        except KeyError as exc:
            raise HTTPException(status_code=404, detail="no such connection") from exc
        except (httpx.HTTPError, OSError, ValueError) as exc:
            # Generic detail — the exception text can carry the plaintext key (holistic HIGH).
            logger.warning("model discovery failed: %s", type(exc).__name__)
            raise HTTPException(status_code=502, detail="model discovery failed") from exc

    @app.post("/providers/{connection_id}/test", **_out(S.ProbeOutcome))
    async def test_provider(
        request: Request,
        connection_id: str,
        body: dict[str, Any] = Body(default={}),  # noqa: B008
    ) -> dict[str, Any]:
        """Probe a connection with a 1-token call (slice 3). Optional `{model, reasoning_effort}`
        (D-71: checks the model accepts that effort); returns `{ok, detail}` — a provider failure
        is `ok:false`, not an HTTP error. Operator-only."""
        _require_operator(request)
        if deps.test_connection is None:
            raise HTTPException(status_code=501, detail="connection test not enabled")
        effort = _effort_field(body)
        try:
            return await deps.test_connection(connection_id, str(body.get("model") or ""), effort)
        except KeyError as exc:
            raise HTTPException(status_code=404, detail="no such connection") from exc
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=_why(exc)) from exc

    @app.post("/providers/reload", **_out(S.Reloaded))
    async def reload_providers(request: Request) -> dict[str, Any]:
        """Rebuild this instance's provider router from the registry — no restart (slice 4).
        Operator-only. An empty registry leaves the seed router in place (`reloaded:false`)."""
        _require_operator(request)
        if deps.reload_router is None:
            raise HTTPException(status_code=501, detail="router reload not enabled")
        return await deps.reload_router()

    @app.get("/extraction-policy", **_out(S.ExtractionPolicyOut))
    async def get_extraction_policy_ep(request: Request) -> dict[str, Any]:
        """The instance's emergent-extraction policy (D-49/D-50): which categories play may create —
        `{extract_actors, extract_places, extract_factions, extract_threads, extract_claims}`.
        Operator-only (D-44)."""
        _require_operator(request)
        return (await _mgmt().get_extraction_policy()).model_dump()

    @app.patch("/extraction-policy", **_out(S.ExtractionPolicyOut))
    async def patch_extraction_policy_ep(
        request: Request,
        body: dict[str, Any] = Body(...),  # noqa: B008
    ) -> dict[str, Any]:
        """Update the emergent-extraction policy — send any subset of the five booleans (D-49/D-50).
        Operator-only (D-44). Disabling `extract_claims` degrades recall (the client disclaims)."""
        _require_operator(request)
        store = _mgmt()
        fields = (
            "extract_actors",
            "extract_places",
            "extract_factions",
            "extract_threads",
            "extract_claims",
        )
        updates = {k: body[k] for k in fields if k in body}
        if any(not isinstance(v, bool) for v in updates.values()):  # bool("false") is True
            raise HTTPException(status_code=400, detail="policy values must be true or false")
        updated = (await store.get_extraction_policy()).model_copy(update=updates)
        await store.set_extraction_policy(updated)
        return updated.model_dump()

    @app.post("/providers/codex/start", **_out(S.CodexLogin))
    async def codex_start_ep(
        request: Request,
        body: dict[str, Any] = Body(default={}),  # noqa: B008
    ) -> dict[str, Any]:
        """Begin a Codex (ChatGPT-subscription) OAuth device login. Returns the short `user_code`
        to display + a `login_id` to poll. Optional `{name}` names the resulting connection.
        Operator-only (D-44); no credential exists yet, so nothing is stored."""
        from uro_core.providers.codex_auth import CodexAuthError

        _require_operator(request)
        if deps.codex_start is None:
            raise HTTPException(status_code=501, detail="codex login not enabled")
        name = str(body.get("name") or "").strip() or "codex"
        try:
            return await deps.codex_start(name)
        except CodexAuthError as exc:
            logger.warning("codex device-code request failed: %s", type(exc).__name__)
            raise HTTPException(status_code=502, detail="codex device-code request failed") from exc

    @app.post("/providers/codex/poll", **_out(S.CodexPoll))
    async def codex_poll_ep(
        request: Request,
        body: dict[str, Any] = Body(default={}),  # noqa: B008
    ) -> dict[str, Any]:
        """Poll a pending Codex login by `{login_id}`. Returns `{status:"pending"}` until the user
        approves, then `{status:"connected", connection_id, credential_id, models}` once tokens are
        exchanged and a codex connection is created. Operator-only (D-44)."""
        from uro_core.providers.codex_auth import (
            CodexAuthError,
            CodexRateLimited,
            CodexReauthRequired,
        )

        _require_operator(request)
        if deps.codex_poll is None:
            raise HTTPException(status_code=501, detail="codex login not enabled")
        login_id = str(body.get("login_id") or "")
        if not login_id:
            raise HTTPException(status_code=400, detail="login_id is required")
        try:
            return await deps.codex_poll(login_id)
        except KeyError as exc:
            raise HTTPException(status_code=404, detail="unknown or expired login") from exc
        except CodexRateLimited as exc:
            raise HTTPException(status_code=429, detail="rate-limited; retry shortly") from exc
        except CodexReauthRequired as exc:
            raise HTTPException(
                status_code=400, detail="authorization expired or denied — restart the login"
            ) from exc
        except CodexAuthError as exc:
            logger.warning("codex poll failed: %s", type(exc).__name__)
            raise HTTPException(status_code=502, detail="codex authorization failed") from exc

    @app.post(
        "/campaigns/{campaign_id}/encounters/{encounter_id}/outcome", **_out(S.OutcomeRecorded)
    )
    async def report_outcome(
        campaign_id: str,
        encounter_id: str,
        request: Request,
        bundle: dict[str, Any] = Body(...),  # noqa: B008 (FastAPI DI-style default)
    ) -> dict[str, Any]:
        """Chronicler mode (D-25): an external game reports an outcome bundle; Uro distills it
        into committed events (feats → witness rumors) and notifies the session. OPERATOR-only
        (D-141): it kills people and records what is true, which is the game's own server's to say,
        never a player's."""
        _require_operator(request)
        token = request.query_params.get("token") or _bearer_token(request)
        # A minted token is campaign-scoped (D-39) — an outcome mutates the timeline, so enforce the
        # scope HERE too, not just the WS play channel (D-41 review: this endpoint left it open).
        # Static operator/legacy tokens (token_campaign → None) are server-wide and pass, intended.
        tok_campaign = deps.token_campaign(token) if deps.token_campaign is not None else None
        if tok_campaign is not None and tok_campaign != campaign_id:
            raise HTTPException(status_code=403, detail="token not valid for this campaign")
        if deps.report_outcome is None:
            raise HTTPException(status_code=501, detail="Chronicler mode not enabled")
        try:
            # A malformed/forged bundle (an unknown field under extra='forbid', a bad `v`) raises a
            # pydantic ValidationError (a ValueError) in report_outcome's model_validate — turn it
            # into a loud 400 like every other mutating endpoint (D-41 review: it was a raw 500).
            async with await _writing(campaign_id):
                result = await deps.report_outcome(
                    campaign_id, {**bundle, "encounter_id": encounter_id}
                )
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=f"invalid outcome bundle: {exc}") from exc
        deps.announced.add(result.get("commit_id"), campaign_id)  # (also done by engine_deps)
        await hub.publish(
            campaign_id, {"type": "outcome_recorded", "encounter_id": encounter_id, **result}
        )
        return result

    # --- management surface (docs/18 B3): the CRUD/read endpoints a non-Python or non-co-located
    # consumer needs (before this, only WS play + outcome existed → every management op forced the
    # library). All authed like the rest; 501 if the deps carry no store. ---

    def _auth(request: Request) -> None:
        token = request.query_params.get("token") or _bearer_token(request)
        if deps.resolve_participant(token) is None:
            raise HTTPException(status_code=401, detail="unauthorized")

    def _scope(request: Request) -> tuple[str, str | None, bool]:
        """The caller's (raw token, resolved participant, is-admin) — for self-or-admin token
        scoping (D-39). A caller may mint/join/revoke for THEMSELVES; only an operator (bootstrap
        --token) credential may act for another participant. Never 'any valid token → any identity'
        (which, with durable minting, would be a PC takeover via pc_for_participant)."""
        token = request.query_params.get("token") or _bearer_token(request)
        caller = deps.resolve_participant(token)
        admin = deps.is_admin(token) if deps.is_admin is not None else False
        return token, caller, admin

    def _mgmt() -> EngineStore:
        if deps.store is None:
            raise HTTPException(status_code=501, detail="management surface not enabled")
        return deps.store

    def _require(body: dict[str, Any], key: str) -> Any:
        """A required body field → 400 (not a bare KeyError→500) when a client omits it."""
        if key not in body:
            raise HTTPException(status_code=400, detail=f"missing required field {key!r}")
        return body[key]

    def _require_operator(request: Request) -> None:
        """OPERATOR-only gate (D-44): 401 on a missing/invalid token, then 403 unless the caller
        holds the operator tier (`--admin-token`). A *structural write* to a world's branch
        topology — fork a branch, mint a marker — is operator-only; a player token can READ the
        tree/log (`_auth`) but not reshape it. Same `is_admin` choke point as `_scope`."""
        _, caller, admin = _scope(request)
        if caller is None:
            raise HTTPException(status_code=401, detail="unauthorized")
        if not admin:
            raise HTTPException(status_code=403, detail="operator token required")

    def _reject_foreign_scope(request: Request, campaign_id: str) -> None:
        """A MINTED token is campaign-scoped (D-39): reject it on a DIFFERENT campaign's mutating /
        cost-bearing endpoint — else a token authenticates its participant server-wide (holistic
        review: `time-skip`/`dry-run` left this open, unlike the WS channel + outcome endpoint).
        Static operator/legacy `--token` creds (`token_campaign` → None) stay server-wide."""
        token = request.query_params.get("token") or _bearer_token(request)
        tok_campaign = deps.token_campaign(token) if deps.token_campaign is not None else None
        if tok_campaign is not None and tok_campaign != campaign_id:
            raise HTTPException(status_code=403, detail="token not valid for this campaign")

    async def _campaign(request: Request, campaign_id: str, *, seated: bool = True) -> Campaign:
        """The campaign a caller may act on: the one check behind every `/campaigns/{id}` route a
        player reaches (D-141). 401 without a token; 403 for a token minted for another campaign;
        404 for none by that id; and, when `seated`, 403 for a player with no character here,
        now or before it ended. An operator passes. `seated=False` is for what comes before a
        seat: seeing the campaign, trying a character, joining."""
        _auth(request)
        _reject_foreign_scope(request, campaign_id)
        store = _mgmt()
        campaign = await store.get_campaign(campaign_id)
        if campaign is None:
            raise HTTPException(status_code=404, detail="no such campaign")
        token, caller, admin = _scope(request)
        if seated and not admin and not await _has_seat(token, caller, campaign_id):
            raise HTTPException(status_code=403, detail="you have no character in this campaign")
        return campaign

    async def _has_seat(token: str, participant: str | None, campaign_id: str) -> bool:
        """A minted token was minted for a seat here; any other needs one (transport-only deps,
        with no store, can't say, and seat nobody)."""
        if deps.token_campaign is not None and deps.token_campaign(token) == campaign_id:
            return True
        return deps.store is None or await deps.store.has_seat(campaign_id, participant or "")

    async def _writing(campaign_id: str) -> asyncio.Lock:
        """The lock of the campaign's branch, which every write to its story takes (D-139)."""
        return hub.beat_lock(await branch_of(campaign_id) or campaign_id)

    def _parse_limit(request: Request, default: int) -> int:
        """Parse `?limit=`: a non-integer OR a NEGATIVE value is bad INPUT → 400 (holistic review: a
        negative limit reached Postgres as `LIMIT -1` and 500'd). `0` is valid (empty page)."""
        try:
            limit = int(request.query_params.get("limit") or default)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail="limit must be an integer") from exc
        if limit < 0:
            raise HTTPException(status_code=400, detail="limit must not be negative")
        return limit

    @app.post("/worlds", **_out(S.WorldOut))
    async def create_world(request: Request, body: dict[str, Any] = Body(...)) -> dict[str, Any]:  # noqa: B008
        # OPERATOR-only (D-46, refining D-44): create_world instantiates a fresh world + main branch
        # — the same structural write as `/worlds/import` (operator-only), so it's gated alike.
        _require_operator(request)
        tone = body.get("tone")
        if isinstance(tone, str):  # allow a bare-string tone from a JSON consumer
            tone = [tone]
        # The world's ruleset, as a pack's `[ruleset]` declares it — id, optional version, and the
        # game's settings (D-30, D-62). create_world refuses an unknown id or bad settings → 400.
        ruleset_id, ruleset_version = body.get("ruleset") or "", body.get("ruleset_version") or ""
        if not isinstance(ruleset_id, str) or not isinstance(ruleset_version, str):
            raise HTTPException(status_code=400, detail="ruleset and ruleset_version are strings")
        ruleset_config = body.get("ruleset_config") or {}
        if not isinstance(ruleset_config, dict):
            raise HTTPException(status_code=400, detail="ruleset_config must be an object")
        # What a platform lists the world by (D-104): a pitch, and a `[content]` declaration in a
        # pack's shape (checked like a pack's).
        description = body.get("description") or ""
        if not isinstance(description, str):
            raise HTTPException(status_code=400, detail="description is a string")
        content = body.get("content") or None  # {} declares nothing (D-104 review)
        if content is not None:
            from uro_core.worldpack.models import ContentDecl

            try:
                content = ContentDecl(**content).model_dump()
            except (TypeError, ValueError) as exc:
                raise HTTPException(status_code=400, detail=f"invalid content: {exc}") from exc
        try:
            # create_world validates a Reaction-Layer rule_pack LOUDLY (the "silent pack death" fix,
            # docs/18): a malformed pack from a REST client is bad INPUT → 400, not a 500.
            pack = body.get("rule_pack") or None
            from uro_core.worldpack.models import CharacterSeed

            raw_characters = body.get("characters") or []
            if not isinstance(raw_characters, list):
                raise HTTPException(status_code=400, detail="characters must be a list")
            characters = [CharacterSeed.model_validate(c).model_dump() for c in raw_characters]
            w = await _mgmt().create_world(
                _require(body, "name"),
                tone=tone,
                rule_pack=pack,
                ruleset_id=ruleset_id,
                ruleset_version=ruleset_version,
                ruleset_config=ruleset_config,
                description=description,
                content=content,
                characters=characters,
            )
        except ValueError as exc:  # pydantic ValidationError (bad rule_pack) subclasses ValueError
            raise HTTPException(status_code=400, detail=f"invalid world: {exc}") from exc
        return w.model_dump()

    @app.get("/worlds/{world_id}/characters", **_out(S.SuggestedCharacters))
    async def world_suggested_characters(world_id: str, request: Request) -> dict[str, Any]:
        """The player characters the world's author suggests (D-113): offers, not actors. Start
        or join a campaign as one with `character: <id>`. Any-authed."""
        _auth(request)
        store = _mgmt()
        world = await store.get_world(world_id)
        if world is None:
            raise HTTPException(status_code=404, detail="no such world")
        return {"characters": await store.world_characters(world.main_branch_id)}

    @app.get("/worlds", **_out(list[S.WorldOut]))
    async def list_worlds(request: Request) -> list[dict[str, Any]]:
        _auth(request)
        return [w.model_dump() for w in await _mgmt().list_worlds()]

    @app.post("/worlds/validate", **_out(S.PackValidation))
    async def validate_world_pack(
        request: Request,
        pack: UploadFile = File(...),  # noqa: B008 (FastAPI DI-style default)
    ) -> dict[str, Any]:
        """Validate an uploaded world pack (a `.zip` of the pack directory) → its sufficiency grade
        + gaps (BE-6, `uro world validate`). PARSE-ONLY: nothing is imported, no world state is
        touched — a plain any-authed read-shaped op, guarded against untrusted input (a size cap + a
        zip-slip-safe extraction). Importing a pack is `POST /worlds/create` (operator-only)."""
        _auth(request)
        from uro_core.errors import PackError
        from uro_core.worldpack.create import ruleset_problem
        from uro_core.worldpack.parse import parse_pack
        from uro_core.worldpack.sufficiency import check_sufficiency

        data = await pack.read()
        with tempfile.TemporaryDirectory() as tmp:
            root = await asyncio.to_thread(_safe_extract_pack, data, Path(tmp))
            try:
                parsed = await asyncio.to_thread(parse_pack, root)
            except PackError as exc:  # a malformed pack is bad INPUT → 400, not a 500
                raise HTTPException(status_code=400, detail=f"invalid pack: {exc}") from exc
            # a server with a store knows whether play may create actors (generate_population, D-49)
            makes_people = (
                (await deps.store.get_extraction_policy()).extract_actors if deps.store else True
            )
            report = check_sufficiency(parsed, play_creates_actors=makes_people)
            rid = parsed.manifest.ruleset.id
            problem = ruleset_problem(parsed)  # an unknown id, or settings it refuses (D-62)
            return {
                "name": parsed.manifest.name,
                "grade": report.grade,
                "counts": {
                    "places": len(parsed.places),
                    "actors": len(parsed.actors),
                    "factions": len(parsed.factions),
                    "threads": len(parsed.threads),
                },
                "dimensions": [d.model_dump() for d in report.dimensions],
                "ruleset_id": rid,
                "ruleset_ok": problem is None,
                "ruleset_problem": problem,
                "gaps": report.gaps,
            }

    @app.post("/worlds/parse", **_out(S.ParsedPack))
    async def parse_world_pack(
        request: Request,
        pack: UploadFile = File(...),  # noqa: B008 (FastAPI DI-style default)
    ) -> dict[str, Any]:
        """An uploaded pack (a `.zip` of the pack directory) as Uro reads it (D-105): the manifest
        with every default filled in, the seeds, lore, prompt files and rule pack, as `WorldPack`
        holds them, so a tool that edits, diffs or converts packs needn't re-read TOML and YAML.
        Writes nothing, with `/worlds/validate`'s upload guards and authority (any-authed: it
        returns only what the caller sent)."""
        _auth(request)
        from uro_core.errors import PackError
        from uro_core.worldpack.parse import parse_pack

        data = await pack.read()
        with tempfile.TemporaryDirectory() as tmp:
            root = await asyncio.to_thread(_safe_extract_pack, data, Path(tmp))
            try:
                parsed = await asyncio.to_thread(parse_pack, root)
            except PackError as exc:  # a malformed pack is bad INPUT → 400, not a 500
                raise HTTPException(status_code=400, detail=f"invalid pack: {exc}") from exc
        return parsed.model_dump(mode="json")

    @app.get("/rules/schema", **_out(S.RulesSchema))
    async def rules_schema(request: Request) -> dict[str, Any]:
        """The world-rules grammar as JSON Schema (D-105), as `GET /rulesets` serves a ruleset's
        settings schema: any-authed, no world state."""
        _auth(request)
        from uro_core.worldpack import rules as R

        return {
            "rules_api_version": R.RULES_API_VERSION,
            "supported_versions": sorted(R._SUPPORTED_VERSIONS),
            "rule_pack_schema": R.rule_pack_schema(),
        }

    @app.post("/rules/validate", **_out(S.RulesCheck))
    async def rules_validate(request: Request, body: Any = Body(...)) -> dict[str, Any]:  # noqa: B008
        """Check a rule pack on its own (D-105), exactly as creating a world would: the body is the
        pack as `POST /worlds` takes its `rule_pack` ({rules_api_version, rules, agendas}). A bad
        pack is a 200 with `ok: false` and each problem located, so an editor can mark it.
        Any-authed; writes nothing."""
        _auth(request)
        from pydantic import ValidationError
        from uro_core.worldpack.rules import check_rule_pack

        def count(key: str) -> int:
            items = body.get(key) if isinstance(body, dict) else None
            return len(items) if isinstance(items, list) else 0

        try:
            check_rule_pack(body)
        except ValidationError as exc:
            problems = [
                {"loc": list(e["loc"]), "message": e["msg"]} for e in exc.errors(include_url=False)
            ]
            return {
                "ok": False,
                "rules": count("rules"),
                "agendas": count("agendas"),
                "problems": problems,
            }
        except ValueError as exc:
            return {
                "ok": False,
                "rules": count("rules"),
                "agendas": count("agendas"),
                "problems": [{"loc": [], "message": str(exc)}],
            }
        return {"ok": True, "rules": count("rules"), "agendas": count("agendas"), "problems": []}

    @app.post("/worlds/create", **_out(S.PackCreated))
    async def create_world_from_pack(
        request: Request,
        pack: UploadFile = File(...),  # noqa: B008 (FastAPI DI-style default)
    ) -> dict[str, Any]:
        """Import an uploaded world pack (a `.zip` of the pack directory) as a new world — `uro
        world create` over the API, through the same core path (`worldpack.create.import_pack`).
        `?backfill=true` AI-fills a thin pack's gaps first and commits them, tagged ai_backfill.
        OPERATOR-only (D-44): a structural write, and backfill is a live, uncapped LLM call."""
        _require_operator(request)
        if deps.import_pack is None:
            raise HTTPException(status_code=501, detail="management surface not enabled")
        flag = (request.query_params.get("backfill") or "false").lower()
        if flag not in ("true", "false"):
            raise HTTPException(status_code=400, detail="backfill must be true or false")
        from uro_core.errors import PackError, ProviderError
        from uro_core.worldpack.parse import parse_pack

        data = await pack.read()
        with tempfile.TemporaryDirectory() as tmp:
            root = await asyncio.to_thread(_safe_extract_pack, data, Path(tmp))
            try:
                parsed = await asyncio.to_thread(parse_pack, root)
                result = await deps.import_pack(parsed, flag == "true")
            except NotImplementedError as exc:
                raise HTTPException(status_code=501, detail=_why(exc)) from exc
            except ProviderError as exc:  # a live-model failure is upstream → 502
                raise HTTPException(status_code=502, detail=f"provider error: {exc}") from exc
            except (PackError, ValueError) as exc:  # bad pack / unknown ruleset / bad rule pack
                raise HTTPException(status_code=400, detail=f"invalid pack: {exc}") from exc
        w = result.world
        return {
            "world_id": w.world_id,
            "main_branch_id": w.main_branch_id,
            "name": w.name,
            "grade": result.grade,
            "backfilled": result.backfilled,
        }

    @app.post("/worlds/{world_id}/seed", **_out(S.SeedResultOut))
    async def seed_world_from_pack(
        world_id: str,
        request: Request,
        pack: UploadFile | None = File(None),  # noqa: B008 (FastAPI DI-style default)
    ) -> dict[str, Any]:
        """Run History seeding (`?seed=`, default 42) on a world: a seed-dependent past (power
        groups, leaders, conflicts, in the manifest's `[history.vocabulary]`, D-97) on its authored
        geography — `uro world seed` over the API. It reads the manifest the world keeps (D-104),
        so no upload is needed; a world made before worlds kept theirs takes the pack it was
        created from. OPERATOR-only (D-44): a structural write on the main branch."""
        _require_operator(request)
        if deps.seed_world is None:
            raise HTTPException(status_code=501, detail="management surface not enabled")
        try:
            seed = int(request.query_params.get("seed") or 42)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail="seed must be an integer") from exc
        world = await _mgmt().get_world(world_id)
        if world is None:
            raise HTTPException(status_code=404, detail="no such world")
        from uro_core.errors import PackError
        from uro_core.worldpack.parse import parse_pack

        if pack is None:
            try:
                result = await deps.seed_world(world, None, seed)
            except PackError as exc:
                raise HTTPException(status_code=400, detail=_why(exc)) from exc
            return result.model_dump()
        data = await pack.read()
        with tempfile.TemporaryDirectory() as tmp:
            root = await asyncio.to_thread(_safe_extract_pack, data, Path(tmp))
            try:
                result = await deps.seed_world(world, parse_pack(root), seed)
            except PackError as exc:
                raise HTTPException(status_code=400, detail=f"invalid pack: {exc}") from exc
        return result.model_dump()

    @app.post("/worlds/backfill", **_out(S.Backfill))
    async def backfill_world_pack(
        request: Request,
        pack: UploadFile = File(...),  # noqa: B008 (FastAPI DI-style default)
    ) -> dict[str, Any]:
        """AI-fill an uploaded thin pack's gaps, PREVIEW-only (BE-7, `uro world backfill`) — return
        the augmented seeds (each tagged `provenance=ai_backfill`) + before/after grade, committing
        NOTHING. **OPERATOR-only (D-44):** it makes a live, uncapped LLM call (the engine exposes
        cost, never caps it), so a plain player token can't burn model budget. Like
        `/worlds/validate` this is pack-UPLOAD-shaped, not `/worlds/{w}/`: backfill needs the pack's
        manifest/lore (sufficiency gaps), which a stored world doesn't persist. Committing the
        seeds is `POST /worlds/create?backfill=true` (or `uro world create --backfill`). Every gap
        has a filler (D-108): one live call per gap. Seeds with an empty name are named first and
        come back in `names` (id to name, D-129). `?only=names` (or any comma-separated steps of
        names, geography, power, population, conflict, tone, history, characters) runs just
        those."""
        _require_operator(request)
        if deps.backfill is None:
            raise HTTPException(status_code=501, detail="backfill not enabled (no provider wired)")
        from uro_core.worldpack.backfill import STEPS

        asked = request.query_params.get("only")
        only: frozenset[str] | None = None
        if asked is not None:
            only = frozenset(part.strip() for part in asked.split(",") if part.strip())
            if not only or not only <= set(STEPS):
                raise HTTPException(status_code=400, detail=f"only: any of {', '.join(STEPS)}")
        from uro_core.errors import PackError, ProviderError
        from uro_core.worldpack.parse import parse_pack
        from uro_core.worldpack.sufficiency import check_sufficiency

        data = await pack.read()
        with tempfile.TemporaryDirectory() as tmp:
            root = await asyncio.to_thread(_safe_extract_pack, data, Path(tmp))
            try:
                parsed = await asyncio.to_thread(parse_pack, root)
            except PackError as exc:  # a malformed pack is bad INPUT → 400
                raise HTTPException(status_code=400, detail=f"invalid pack: {exc}") from exc
            # graded as /worlds/validate and /worlds/create grade it (generate_population, D-81)
            makes_people = (
                (await deps.store.get_extraction_policy()).extract_actors if deps.store else True
            )
            before = check_sufficiency(parsed, play_creates_actors=makes_people)
            try:
                # the filter rides only to a backfill that takes one (an embedder's may not)
                augmented, added = await (
                    deps.backfill(parsed) if only is None else deps.backfill(parsed, only)  # type: ignore[call-arg]
                )
            except TypeError as exc:
                raise HTTPException(
                    status_code=501, detail="this backfill takes no `only`"
                ) from exc
            except ProviderError as exc:  # a live-model failure is upstream, not bad input → 502
                raise HTTPException(status_code=502, detail=f"provider error: {exc}") from exc
            after = check_sufficiency(augmented, play_creates_actors=makes_people)

            def _names(of: WorldPack) -> list[tuple[str, str]]:
                seeds = [(s.id, s.name) for s in of.places]
                seeds += [(s.id, s.name) for s in of.factions]
                return [*seeds, *((s.id, s.name) for s in of.actors)]

            nameless = {ref for ref, name in _names(parsed) if not name.strip()}

            def made(items: list[Any]) -> list[dict[str, Any]]:
                return [i.model_dump() for i in items if i.provenance == "ai_backfill"]

            return {  # a preview: nothing is committed (POST /worlds/create?backfill=true does)
                "name": parsed.manifest.name,
                "before_grade": before.grade,
                "after_grade": after.grade,
                "added": added,
                "filled": augmented.manifest.backfilled,  # the dimensions filled (D-108)
                # what the machine named of the author's own things: id to name (D-129)
                "names": {
                    ref: name for ref, name in _names(augmented) if ref in nameless and name.strip()
                },
                "seeds": made(augmented.threads),  # conflict seeds (the pre-D-108 field)
                "places": made(augmented.places),
                "factions": made(augmented.factions),
                "actors": made(augmented.actors),
                "claims": made(augmented.claims),
                "tone": augmented.manifest.tone if "tone" in augmented.manifest.backfilled else [],
            }

    @app.post("/worlds/probe", **_out(S.Probe))
    async def probe_world_pack(
        request: Request,
        pack: UploadFile = File(...),  # noqa: B008 (FastAPI DI-style default)
    ) -> dict[str, Any]:
        """Run the model-capability probe suite against an uploaded pack (BE-7, `uro world probe`) →
        a judge-scored report (structured-output gate + content-rating), **warn-not-fail** (D-24): a
        weak/refusing model yields `status=warn|fail`, never an error. The report is a `200` and
        `ok` is the machine verdict. **OPERATOR-only (D-44):** it makes several live LLM calls.
        `?tries=` (default 3, capped) governs only the structured-output probe. Pack-upload-shaped
        (probe reads `manifest.content`, not persisted on a stored world)."""
        _require_operator(request)
        if deps.probe is None:
            raise HTTPException(status_code=501, detail="probe not enabled (no provider wired)")
        try:
            tries = int(request.query_params.get("tries") or 3)
        except ValueError as exc:  # ?tries=abc is bad input → 400
            raise HTTPException(status_code=400, detail="tries must be an integer") from exc
        if tries < 1 or tries > 10:  # cap the live-call fan-out (operator, but still bounded)
            raise HTTPException(status_code=400, detail="tries must be between 1 and 10")
        from uro_core.errors import PackError, ProviderError
        from uro_core.worldpack.parse import parse_pack

        data = await pack.read()
        with tempfile.TemporaryDirectory() as tmp:
            root = await asyncio.to_thread(_safe_extract_pack, data, Path(tmp))
            try:
                parsed = await asyncio.to_thread(parse_pack, root)
            except PackError as exc:
                raise HTTPException(status_code=400, detail=f"invalid pack: {exc}") from exc
            try:
                report = await deps.probe(parsed.manifest, tries)
            except ProviderError as exc:
                raise HTTPException(status_code=502, detail=f"provider error: {exc}") from exc
            body = report.model_dump()
            # ok / warnings are @property → not in model_dump(); surface them explicitly as the
            # machine verdict + human summary (warn-not-fail: a failing probe is still a 200).
            body["ok"] = report.ok
            body["warnings"] = report.warnings
            return body

    @app.get("/worlds/{world_id}/branches", **_out(S.Branches))
    async def list_world_branches(world_id: str, request: Request) -> dict[str, Any]:
        """The branch tree + markers for a world (docs/03, docs/18 B3). A plain any-authed READ:
        `_auth` only, NO operator gate — D-44 scopes only structural writes / act-for-another to
        `is_admin`; reads stay open. Mirrors `uro branch list`: each branch carries its in-fiction
        `world_day` (default 0 when the branch has no world_time events yet)."""
        _auth(request)
        store = _mgmt()
        if await store.get_world(world_id) is None:
            raise HTTPException(status_code=404, detail="no such world")
        branches = await store.list_branches(world_id)
        days = await store.current_world_time_batch([b.branch_id for b in branches])
        markers = await store.list_markers(world_id)
        return {
            "branches": [
                {**b.model_dump(), "world_day": days.get(b.branch_id, 0)} for b in branches
            ],
            "markers": [m.model_dump() for m in markers],
        }

    @app.delete("/worlds/{world_id}", **_out(S.Removed))
    async def delete_world_endpoint(world_id: str, request: Request) -> dict[str, Any]:
        """Remove a world and everything it holds, for good (D-99, `uro world delete`): a privacy
        wipe, not an event. OPERATOR-only. Its campaigns' open sockets are closed (4404)."""
        _require_operator(request)
        store = _mgmt()
        if await store.get_world(world_id) is None:
            raise HTTPException(status_code=404, detail="no such world")
        doomed = {c.campaign_id for c in await store.list_campaigns(world_id)}
        removed = await store.delete_world(world_id)
        await _close_campaign_sockets(doomed)
        return {"removed": removed}

    @app.delete("/worlds/{world_id}/branches/{name}", **_out(S.Removed))
    async def delete_world_branch(world_id: str, name: str, request: Request) -> dict[str, Any]:
        """Remove a branch, its campaigns and the commits only it reaches (D-99, `uro branch
        delete`); shared history stays. OPERATOR-only. `main` → 400 (remove the world)."""
        _require_operator(request)
        store = _mgmt()
        if await store.get_world(world_id) is None:
            raise HTTPException(status_code=404, detail="no such world")
        branch = await _branch_ref(store, world_id, name)  # by name or by id
        doomed = {
            c.campaign_id
            for c in await store.list_campaigns(world_id)
            if c.branch_id == branch.branch_id
        }
        try:
            removed = await store.delete_branch(branch.branch_id)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=_why(exc)) from exc
        await _close_campaign_sockets(doomed)
        return {"removed": removed}

    @app.post("/worlds/{world_id}/branches", **_out(S.Forked))
    async def fork_world_branch(
        world_id: str,
        request: Request,
        body: dict[str, Any] = Body(...),  # noqa: B008
    ) -> dict[str, Any]:
        """Fork a branch from any commit or marker (BE-2, docs/03). OPERATOR-only (D-44 — a fork is
        a structural write: copy-on-fork rebuilds projections + copies memory rows). `from_ref` is a
        marker name OR a raw commit id (markers win on collision). `time_skip_days>0` advances
        in-fiction time on the new branch and fires downtime agenda rules — parity with
        `uro branch fork --time-skip-days`."""
        _require_operator(request)
        store = _mgmt()
        if await store.get_world(world_id) is None:
            raise HTTPException(status_code=404, detail="no such world")
        from_ref = _require(body, "from_ref")
        name = _require(body, "name")
        try:
            days = int(body.get("time_skip_days") or 0)
        except (TypeError, ValueError) as exc:  # a non-numeric time_skip_days is bad input, not 500
            raise HTTPException(
                status_code=400, detail="time_skip_days must be an integer"
            ) from exc
        if days < 0:
            raise HTTPException(status_code=400, detail="time_skip_days must be >= 0")
        try:
            # fork_branch resolves the ref internally: a duplicate branch name → ValueError, an
            # unknown marker/commit → KeyError. Both are bad INPUT → 400 (never a raw 500).
            branch = await store.fork_branch(world_id, from_ref, name)
        except (ValueError, KeyError) as exc:
            raise HTTPException(status_code=400, detail=_why(exc)) from exc
        result = (
            branch.model_dump()
        )  # {branch_id, world_id, name, head_commit(fork pt), forked_from}
        if days > 0:
            if deps.advance_branch_time is None:
                raise HTTPException(status_code=501, detail="time-skip not enabled")
            # A separate txn from the fork (same non-atomicity as the CLI): the fork is durable; a
            # failed skip leaves the new branch standing at the fork point.
            result["world_day"] = await deps.advance_branch_time(branch.branch_id, days)
            fresh = await store.get_branch(
                branch.branch_id
            )  # the head advanced past the fork point
            if fresh is not None:
                result["head_commit"] = fresh.head_commit
        return result

    @app.post("/worlds/{world_id}/markers", **_out(S.MarkerOut))
    async def create_world_marker(
        world_id: str,
        request: Request,
        body: dict[str, Any] = Body(...),  # noqa: B008
    ) -> dict[str, Any]:
        """Name a branch's current head with an immutable marker (BE-3, docs/03). OPERATOR-only
        (D-44 — a structural ref write). Markers name a branch HEAD, not an arbitrary commit;
        `branch` defaults to `main`. Mirrors `uro branch mark`."""
        _require_operator(request)
        store = _mgmt()
        if await store.get_world(world_id) is None:
            raise HTTPException(status_code=404, detail="no such world")
        name = _require(body, "name")
        b = await _branch_ref(store, world_id, body.get("branch") or "main")
        try:
            marker = await store.create_marker(world_id, name, b.branch_id)
        except ValueError as exc:  # duplicate marker name (UNIQUE per world) = bad input
            raise HTTPException(status_code=400, detail=_why(exc)) from exc
        except KeyError as exc:  # removed since it was looked up
            raise HTTPException(status_code=404, detail=_why(exc)) from exc
        return marker.model_dump()

    @app.get("/worlds/{world_id}/log", **_out(S.Log))
    async def world_branch_log(world_id: str, request: Request) -> dict[str, Any]:
        """A branch's commit lineage, git-log style (BE-3, docs/03), for an operator or a player
        with a character on that branch. Head→genesis order;
        `?branch=` (default `main`), `?limit=` (default 20)."""
        _auth(request)
        store = _mgmt()
        if await store.get_world(world_id) is None:
            raise HTTPException(status_code=404, detail="no such world")
        limit = _parse_limit(request, 20)
        b = await _branch_ref(store, world_id, request.query_params.get("branch") or "main")
        token, caller, admin = _scope(request)
        if not admin:  # its lines are players' own words: for who plays on that branch (D-141)
            here = [c for c in await store.list_campaigns(world_id) if c.branch_id == b.branch_id]
            if not any([await _has_seat(token, caller, c.campaign_id) for c in here]):
                raise HTTPException(status_code=403, detail="you have no character on this branch")
        entries = await store.lineage(b.branch_id, limit)
        return {
            "branch": b.name,
            "branch_id": b.branch_id,
            "head_depth": b.head_depth,
            "entries": [e.model_dump() for e in entries],
        }

    @app.get("/worlds/{world_id}/events", **_out(S.Events))
    async def world_events(world_id: str, request: Request) -> dict[str, Any]:
        """The raw event log along a branch, filterable (BE-4, docs/12). OPERATOR-only (D-45): the
        raw log carries omniscient truth — `ClaimRecorded` truth-values, hidden beliefs, `caused_by`
        — so it is a GM/operator observability surface, never a player read. `?branch=` (default
        `main`); optional `?type=`, `?entity_ref=`, `?caused_by=`; `?limit=` (default 50)."""
        _require_operator(request)
        store = _mgmt()
        if await store.get_world(world_id) is None:
            raise HTTPException(status_code=404, detail="no such world")
        limit = _parse_limit(request, 50)
        b = await _branch_ref(store, world_id, request.query_params.get("branch") or "main")
        events = await store.branch_events(
            b.branch_id,
            event_type=request.query_params.get("type"),
            entity_ref=request.query_params.get("entity_ref"),
            caused_by=request.query_params.get("caused_by"),
            limit=limit,
        )
        return {"branch": b.name, "events": [e.model_dump() for e in events]}

    @app.get("/worlds/{world_id}/commits/{commit_id}", **_out(S.CommitOut))
    async def world_commit_detail(
        world_id: str, commit_id: str, request: Request
    ) -> dict[str, Any]:
        """One commit's ordered events + metadata (BE-4, docs/12). OPERATOR-only (D-45 — raw
        events). `commit_id` may be a full id, a unique prefix, or a marker (like `uro show`).
        404 if it is not in this world."""
        _require_operator(request)
        store = _mgmt()
        try:
            commit_id = await store.resolve_ref(world_id, commit_id)
        except KeyError as exc:
            raise HTTPException(status_code=404, detail="no such commit") from exc
        detail = await store.commit_detail(world_id, commit_id)
        if detail is None:
            raise HTTPException(status_code=404, detail="no such commit")
        return detail.model_dump()

    @app.get("/worlds/{world_id}/state", **_out(S.WorldState))
    async def world_state(world_id: str, request: Request) -> dict[str, Any]:
        """A world's projections at a branch head (`?branch=`, default main) or at ANY commit
        (`?at=` a marker, commit id, or unique prefix — materialized like a fork, then discarded;
        nothing is written). `?sections=` as for the campaign state (default the scene sections).
        OPERATOR-only (D-45): any branch or past commit, every section — the GM's timeline view."""
        _require_operator(request)
        store = _mgmt()
        if await store.get_world(world_id) is None:
            raise HTTPException(status_code=404, detail="no such world")
        raw = request.query_params.get("sections") or "actors,threads,places,factions"
        sections = [x for x in raw.split(",") if x]
        at, branch = request.query_params.get("at"), request.query_params.get("branch")
        if at and branch:
            raise HTTPException(status_code=400, detail="give at= or branch=, not both")
        try:
            if at:
                commit_id, state = await store.state_at(world_id, at, sections)
                return {"at": commit_id, "state": state}
            b = await _branch_ref(store, world_id, branch or "main")
            across = await store.query_across([b.branch_id], sections)
            return {"branch": b.name, "at": b.head_commit, "state": across[b.branch_id]}
        except KeyError as exc:  # an unknown or ambiguous commit ref
            raise HTTPException(status_code=404, detail=_why(exc)) from exc
        except ValueError as exc:  # an unknown section — typo-loud
            raise HTTPException(status_code=400, detail=_why(exc)) from exc

    @app.get("/worlds/{world_id}/diff", **_out(S.Diff))
    async def world_branch_diff(world_id: str, request: Request) -> dict[str, Any]:
        """What differs between two branches of a world, per projection section (docs/18 B5,
        `uro branch diff`): `{section: {added, removed, changed}}` keyed by each section's primary
        key, from `?a=` to `?b=` (branch names; `?sections=` narrows). OPERATOR-only (D-45): the
        rows are omniscient state — claim truth values, hidden beliefs, sheets."""
        _require_operator(request)
        store = _mgmt()
        if await store.get_world(world_id) is None:
            raise HTTPException(status_code=404, detail="no such world")
        ids, names = [], []
        for side in ("a", "b"):
            ref = request.query_params.get(side)
            if not ref:
                raise HTTPException(
                    status_code=400, detail=f"missing ?{side}= (a branch name or id)"
                )
            b = await _branch_ref(store, world_id, ref)
            ids.append(b.branch_id)
            names.append(b.name)
        raw = request.query_params.get("sections")
        sections = [x for x in raw.split(",") if x] if raw else None
        try:
            diff = await store.diff_branches(ids[0], ids[1], sections)
        except ValueError as exc:  # an unknown section — typo-loud → 400
            raise HTTPException(status_code=400, detail=_why(exc)) from exc
        return {"a": names[0], "b": names[1], "diff": diff}

    @app.get("/worlds/{world_id}/chronicle", **_out(S.Chronicle))
    async def world_chronicle(world_id: str, request: Request) -> dict[str, Any]:
        """A branch's recent beats, world-scoped (BE-10, docs/08) — the world twin of the
        campaign chronicle. OPERATOR-only: unlike the campaign read (a player's own current
        branch), this reads ANY named branch — including sibling what-if forks the player isn't
        in — so it's a GM/operator timeline-inspection surface (same family as `/log`, `/events`).
        `?branch=` (default `main`), `?limit=` (default 20)."""
        _require_operator(request)
        store = _mgmt()
        if await store.get_world(world_id) is None:
            raise HTTPException(status_code=404, detail="no such world")
        b = await _branch_ref(store, world_id, request.query_params.get("branch") or "main")
        limit = _parse_limit(request, 20)
        # (no `player_view`: there is no one campaign here to say whose character is whose)
        records = without_views(await store.beat_records(b.branch_id, limit))
        return {"branch": b.name, "beats": [_chronicle_beat(r) for r in records]}

    # Every field, set or default: the bundle's `v` is a default, and a bundle must carry its format
    # version like `uro world export` writes it (review: exclude_unset dropped it).
    @app.get("/worlds/{world_id}/export", response_model=S.WorldBundleOut)
    async def export_world_bundle(world_id: str, request: Request) -> WorldBundle:
        """Export the whole world as a portable, hash-chain-verified bundle (BE-8, docs/08) —
        mirrors `uro world export`. OPERATOR-only (D-45): the bundle carries the ENTIRE event log
        (omniscient truth + beliefs), so it's bulk disclosure, never player-facing. The response IS
        the `.uwp` JSON; a consumer saves it verbatim and can re-import it anywhere. The bundle is
        materialized in memory (the log can be large) — cap it at a reverse proxy for production."""
        _require_operator(request)
        store = _mgmt()
        if await store.get_world(world_id) is None:
            raise HTTPException(status_code=404, detail="no such world")
        return await store.export_world(world_id)

    @app.post("/worlds/import", **_out(S.WorldOut))
    async def import_world_bundle(
        request: Request,
        body: dict[str, Any] = Body(...),  # noqa: B008
    ) -> dict[str, Any]:
        """Import a world bundle (BE-8, docs/08) — mirrors `uro world import`. OPERATOR-only (D-44:
        a structural write that instantiates a fresh world). The bundle's SHA-256 hash chain is
        recomputed and a tampered/altered bundle is rejected with 400 BEFORE anything is written;
        on success the world is re-instantiated with remapped ids and projections rebuilt by replay.
        The bundle rides in the JSON body (buffered in memory, like the CLI reading the `.uwp`
        file) — cap the body at a reverse proxy for production."""
        _require_operator(request)
        store = _mgmt()
        try:
            bundle = WorldBundle.model_validate(body)
        except ValidationError as exc:  # a body that isn't a well-formed bundle is bad input
            raise HTTPException(status_code=400, detail=f"malformed bundle: {exc}") from exc
        try:
            world = await store.import_world(bundle)  # verify_bundle inside → ExportError on tamper
        except ExportError as exc:
            raise HTTPException(
                status_code=400, detail=f"bundle failed verification: {exc}"
            ) from exc
        return world.model_dump()  # {world_id (remapped), name, main_branch_id}

    @app.post("/worlds/{world_id}/campaigns", **_out(S.CampaignCreated))
    async def create_campaign(
        world_id: str,
        request: Request,
        body: dict[str, Any] = Body(...),  # noqa: B008
    ) -> dict[str, Any]:
        _auth(request)
        _reject_foreign_scope(
            request, ""
        )  # a token minted for one campaign starts no other (D-141)
        store = _mgmt()
        world = await store.get_world(world_id)
        if world is None:
            raise HTTPException(status_code=404, detail="no such world")
        participant = _require(body, "participant")
        # Self-or-admin (D-39, holistic review): a caller may start a campaign only for THEMSELVES;
        # only an operator may name another participant — else a player could bind a PCBound naming
        # someone else on the shared main branch (mirrors the `join` guard).
        _, caller, admin = _scope(request)
        if participant != caller and not admin:
            raise HTTPException(
                status_code=403,
                detail="only an operator may start a campaign for another participant",
            )
        new_pc_name = body.get("new_pc_name")
        adopt_actor_id = body.get("adopt_actor_id")
        spec = _spec_field(body)
        ruleset_choice, config_choice = _game_fields(body)
        try:  # a non-int seed (e.g. a JSON array) is TypeError — the block below wouldn't catch it
            seed = int(body.get("seed") or 0)  # docs/18 G-3: reproducible-combat seed
        except (TypeError, ValueError) as exc:
            raise HTTPException(status_code=400, detail="seed must be an integer") from exc
        # Play ANY branch of the world, like `uro campaign new --branch` (by name, or by id): a fork
        # is only playable once a campaign starts on it — the continue/new-life/what-if paths.
        branch = await _branch_ref(store, world_id, body.get("branch") or "main")
        # `own_branch` (D-100): a playthrough of its own — fork `branch` (at its head, or at `from`:
        # a marker or a commit) and start there; removable alone (D-99). Operator-only, like a fork.
        own = body.get("own_branch", False)
        if not isinstance(own, bool):
            raise HTTPException(status_code=400, detail="own_branch must be true or false")
        if not own and (body.get("from") is not None or body.get("branch_name") is not None):
            raise HTTPException(status_code=400, detail="from and branch_name go with own_branch")
        if own:
            _require_operator(request)
            from uro_core.timeline.playthrough import playthrough_branch

            from_ref = body.get("from")
            name = body.get("branch_name")
            if (from_ref is not None and not isinstance(from_ref, str)) or (
                name is not None and not isinstance(name, str)
            ):
                raise HTTPException(status_code=400, detail="from and branch_name are strings")
            try:
                branch = await playthrough_branch(
                    store, world_id, branch, from_ref=from_ref, name=name
                )
            except (ValueError, KeyError) as exc:
                raise HTTPException(status_code=400, detail=_why(exc)) from exc
        try:
            # The campaign's game (D-112): the one it names, else the story a fork came from, else
            # its world's, pinned with its settings; the PC is built from `spec` under it. Every
            # surface goes through `uro_core.characters`, so a REST PbtA campaign is sheeted and
            # pinned exactly like a CLI one.
            from uro_core.characters import start_campaign

            c = await start_campaign(
                store,
                world_id,
                branch.branch_id,
                participant_id=participant,
                new_pc_name=new_pc_name,
                adopt_actor_id=adopt_actor_id,
                spec=spec,
                ruleset_id=ruleset_choice,
                ruleset_config=config_choice,
                seed=seed,
                encounters=str(body.get("encounters") or "auto"),
                holdings=body.get("holdings"),
                character=body.get("character"),
            )
        except CharSpecError as exc:
            if own:
                await store.delete_branch(branch.branch_id)
            raise _spec_refused(exc) from exc
        except (ValueError, KeyError) as exc:  # bad PC choice, or world pins an absent ruleset
            if own:  # nothing half-made: the playthrough's fork goes with the failed start
                await store.delete_branch(branch.branch_id)
            raise HTTPException(status_code=400, detail=_why(exc)) from exc
        except Exception:
            if own:
                await store.delete_branch(branch.branch_id)
            raise
        return {"campaign_id": c.campaign_id, "branch_id": c.branch_id}

    def _campaign_view(c: Campaign, admin: bool) -> dict[str, Any]:
        # The mechanics RNG `seed` makes deterministic combat predictable (holistic review) — it's
        # GM data, not a player read. Expose it only to an operator; strip it for a player token.
        return c.model_dump() if admin else c.model_dump(exclude={"seed"})

    @app.get("/campaigns", **_out(list[S.CampaignView]))
    async def list_campaigns(request: Request) -> list[dict[str, Any]]:
        _auth(request)
        token, _, admin = _scope(request)
        world_id = request.query_params.get("world_id")
        campaigns = await _mgmt().list_campaigns(world_id)
        mine = deps.token_campaign(token) if deps.token_campaign is not None else None
        if mine is not None:  # a minted token knows of the campaign it was minted for (D-141)
            campaigns = [c for c in campaigns if c.campaign_id == mine]
        return [_campaign_view(c, admin) for c in campaigns]

    @app.get("/campaigns/{campaign_id}", **_out(S.CampaignView))
    async def get_campaign(campaign_id: str, request: Request) -> dict[str, Any]:
        c = await _campaign(request, campaign_id, seated=False)
        _, _, admin = _scope(request)
        return _campaign_view(c, admin)

    @app.post("/campaigns/{campaign_id}/join", **_out(S.Joined))
    async def join_campaign(
        campaign_id: str,
        request: Request,
        body: dict[str, Any] = Body(...),  # noqa: B008
    ) -> dict[str, Any]:
        campaign = await _campaign(request, campaign_id, seated=False)
        store = _mgmt()
        participant = _require(body, "participant")
        # Scoped mint (D-39): a caller may seat/mint for THEMSELVES; only an operator credential may
        # seat another — else a durable token for an arbitrary identity would be a PC takeover.
        _, caller, admin = _scope(request)
        if participant != caller and not admin:
            raise HTTPException(
                status_code=403,
                detail="can only join as yourself; seating another needs an operator --token",
            )
        new_pc_name = body.get("new_pc_name")
        adopt_actor_id = body.get("adopt_actor_id")
        spec = _spec_field(body)
        try:
            # Sheet the joining PC from `spec` under the campaign's game (D-112), like CLI join.
            from uro_core.characters import join_campaign as seat

            actor_id = await seat(
                store,
                campaign,
                participant_id=participant,
                new_pc_name=new_pc_name,
                adopt_actor_id=adopt_actor_id,
                spec=spec,
                holdings=body.get("holdings"),
                character=body.get("character"),
            )
        except CharSpecError as exc:
            raise _spec_refused(exc) from exc
        except (ValueError, KeyError) as exc:  # bad PC choice, or an absent pinned ruleset
            raise HTTPException(status_code=400, detail=_why(exc)) from exc
        result: dict[str, Any] = {"actor_id": actor_id}
        # Mint-on-join (D-39): the blessed path to a LIVE credential — a runtime-added player gets a
        # durable token naming EXACTLY the participant just bound on THIS campaign (no restart, no
        # arbitrary-identity mint). Only when the deps carry a token registry (a store-backed one).
        if deps.mint_token is not None:
            result["token"] = await deps.mint_token(participant, campaign_id)
        return result

    @app.post("/campaigns/{campaign_id}/tokens", **_out(S.Minted))
    async def mint_token_endpoint(
        campaign_id: str,
        request: Request,
        body: dict[str, Any] = Body(...),  # noqa: B008
    ) -> dict[str, Any]:
        """Standalone scoped mint (D-39) — the fallback to mint-on-join: issue a durable token for
        an ALREADY-SEATED participant (self-or-admin scope; requires an existing PC binding, so a
        token can't be minted for an unbound identity)."""
        _auth(request)
        _reject_foreign_scope(request, campaign_id)  # a token for campaign X can't mint for Y
        if deps.mint_token is None:
            raise HTTPException(status_code=501, detail="runtime token management not enabled")
        participant = _require(body, "participant")
        _, caller, admin = _scope(request)
        if participant != caller and not admin:
            raise HTTPException(
                status_code=403, detail="can only mint for yourself (or as operator)"
            )
        store = _mgmt()
        if await store.pc_for_participant(campaign_id, participant) is None:
            raise HTTPException(
                status_code=400, detail="participant has no PC on this campaign — join first"
            )
        return {"token": await deps.mint_token(participant, campaign_id)}

    @app.get("/campaigns/{campaign_id}/tokens", **_out(S.Tokens))
    async def list_tokens_endpoint(campaign_id: str, request: Request) -> dict[str, Any]:
        """The campaign's runtime tokens — metadata only (`token_id` is a hash prefix, never the
        token). An operator sees every participant's; anyone else only their own (D-39)."""
        _auth(request)
        _reject_foreign_scope(request, campaign_id)
        if deps.list_tokens is None:
            raise HTTPException(status_code=501, detail="runtime token management not enabled")
        if await _mgmt().get_campaign(campaign_id) is None:
            raise HTTPException(status_code=404, detail="no such campaign")
        _, caller, admin = _scope(request)
        tokens = await deps.list_tokens(campaign_id)
        return {
            "tokens": [
                t.model_dump(mode="json") for t in tokens if admin or t.participant_id == caller
            ]
        }

    @app.post("/campaigns/{campaign_id}/tokens/revoke", **_out(S.Revoked))
    async def revoke_token_endpoint(
        campaign_id: str,
        request: Request,
        body: dict[str, Any] = Body(...),  # noqa: B008
    ) -> dict[str, Any]:
        """Revoke a token (D-39), self-or-admin scoped: `{token}` revokes that token, and
        `{participant}` every live runtime token that participant holds on this campaign — so an
        operator can cut a player's access without holding their token. Blocks a new connect and
        closes the revoked player's open sockets (they leave the turn ring, like a disconnect). The
        PC stays seated: freeing it is `campaign end`. A launch `--token` can't be revoked."""
        _auth(request)
        if deps.revoke_token is None:
            raise HTTPException(status_code=501, detail="runtime token management not enabled")
        if ("token" in body) == ("participant" in body):
            raise HTTPException(status_code=400, detail="give exactly one of token or participant")
        _, caller, admin = _scope(request)
        if "participant" in body:
            _reject_foreign_scope(request, campaign_id)
            participant = body["participant"]
            if not isinstance(participant, str) or not participant:
                raise HTTPException(status_code=400, detail="participant must be a string")
            if participant != caller and not admin:
                raise HTTPException(
                    status_code=403, detail="can only revoke your own tokens (or as operator)"
                )
            if deps.revoke_participant is None:
                raise HTTPException(status_code=501, detail="token management not enabled")
            count = await deps.revoke_participant(participant, campaign_id)
            closed = await _close_revoked_sockets()
            return {"revoked": count > 0, "count": count, "closed_sockets": closed}
        target = _require(body, "token")
        owner = deps.resolve_participant(target)  # whose token is it?
        if owner is not None and owner != caller and not admin:
            raise HTTPException(
                status_code=403, detail="can only revoke your own token (or as operator)"
            )
        revoked = await deps.revoke_token(target)
        return {"revoked": revoked, "closed_sockets": await _close_revoked_sockets()}

    # --- a participant's character (D-112): preview a build, read your own, rebuild until the
    # story starts. Self-or-operator, like join: a player reads and changes only their own. ---

    def _whose(request: Request, requested: Any) -> str:
        _, caller, admin = _scope(request)
        if caller is None:
            raise HTTPException(status_code=401, detail="unauthorized")
        target = str(requested or caller)
        if target != caller and not admin:
            raise HTTPException(status_code=403, detail="only an operator may act for another")
        return target

    @app.post("/worlds/{world_id}/character-preview", **_out(S.CharacterPreview))
    async def world_character_preview(
        world_id: str,
        request: Request,
        body: dict[str, Any] = Body(...),  # noqa: B008
    ) -> dict[str, Any]:
        """The sheet a character spec would make in a NEW campaign on a branch of this world (with
        the `ruleset`/`ruleset_config` that campaign would name), or `{ok: false, problems}` —
        the same build campaign start runs (D-112). Any-authed; writes nothing."""
        _auth(request)
        store = _mgmt()
        if await store.get_world(world_id) is None:
            raise HTTPException(status_code=404, detail="no such world")
        branch = await _branch_ref(store, world_id, body.get("branch") or "main")
        rid, config = _game_fields(body)
        from uro_core.characters import preview_character

        try:
            preview = await preview_character(
                store,
                branch_id=branch.branch_id,
                spec=_spec_field(body),
                ruleset_id=rid,
                ruleset_config=config,
            )
        except (ValueError, KeyError) as exc:  # an unknown ruleset, or settings it refuses
            raise HTTPException(status_code=400, detail=_why(exc)) from exc
        return preview.model_dump()

    @app.post("/campaigns/{campaign_id}/character/preview", **_out(S.CharacterPreview))
    async def campaign_character_preview(
        campaign_id: str,
        request: Request,
        body: dict[str, Any] = Body(...),  # noqa: B008
    ) -> dict[str, Any]:
        """The sheet a spec would make under this campaign's game (to join, or to rebuild), or
        `{ok: false, problems}` (D-112). Any-authed; writes nothing."""
        campaign = await _campaign(request, campaign_id, seated=False)
        store = _mgmt()
        from uro_core.characters import preview_character

        try:
            preview = await preview_character(
                store, branch_id=campaign.branch_id, spec=_spec_field(body), campaign=campaign
            )
        except (ValueError, KeyError) as exc:  # the campaign's ruleset can't be built here
            raise HTTPException(status_code=400, detail=_why(exc)) from exc
        return preview.model_dump()

    async def _propose(
        request: Request,
        branch_id: str,
        campaign_id: str | None,
        body: dict[str, Any],
        rid: str | None = None,
        config: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        description = body.get("description")
        if not isinstance(description, str) or not description.strip():
            raise HTTPException(status_code=400, detail="description must be a non-empty string")
        if deps.propose_character is None:
            raise HTTPException(status_code=501, detail="no model wired for proposals")
        from uro_core.errors import ProviderError

        try:
            return await deps.propose_character(
                branch_id, campaign_id, rid, config, description.strip()
            )
        except ProviderError as exc:
            raise HTTPException(status_code=502, detail=f"the model call failed: {exc}") from exc
        except (ValueError, KeyError) as exc:  # an unknown ruleset, or settings it refuses
            raise HTTPException(status_code=400, detail=_why(exc)) from exc

    @app.post("/worlds/{world_id}/character-proposal", **_out(S.CharacterProposal))
    async def world_character_proposal(
        world_id: str,
        request: Request,
        body: dict[str, Any] = Body(...),  # noqa: B008
    ) -> dict[str, Any]:
        """Propose a character build from a `description` (D-112), for a new campaign on a branch
        of this world (with the `ruleset`/`ruleset_config` it would name): the bound model reads
        the ruleset's spec schema and the world's tone, and the proposal is checked like a preview
        (`ok`, `problems`). Saves nothing. OPERATOR-only: it is a model call (cost, D-44)."""
        _require_operator(request)
        store = _mgmt()
        if await store.get_world(world_id) is None:
            raise HTTPException(status_code=404, detail="no such world")
        branch = await _branch_ref(store, world_id, body.get("branch") or "main")
        rid, config = _game_fields(body)
        return await _propose(request, branch.branch_id, None, body, rid, config)

    @app.post("/campaigns/{campaign_id}/character/proposal", **_out(S.CharacterProposal))
    async def campaign_character_proposal(
        campaign_id: str,
        request: Request,
        body: dict[str, Any] = Body(...),  # noqa: B008
    ) -> dict[str, Any]:
        """Propose a character build from a `description` under this campaign's game (D-112), to
        join with or to rebuild into. Saves nothing. OPERATOR-only (a model call, D-44)."""
        _require_operator(request)
        store = _mgmt()
        campaign = await store.get_campaign(campaign_id)
        if campaign is None:
            raise HTTPException(status_code=404, detail="no such campaign")
        return await _propose(request, campaign.branch_id, campaign_id, body)

    @app.post("/campaigns/{campaign_id}/character/award", **_out(S.CharacterOut))
    async def award_campaign_character(
        campaign_id: str,
        request: Request,
        body: dict[str, Any] = Body(...),  # noqa: B008
    ) -> dict[str, Any]:
        """Growth whoever runs the game gives a character (D-157): `{award, participant?}`, where
        `award` is the ruleset's own (`uro-5e`: `{"levels": 1}` or `{"xp": 300}`). Operator-only. A
        409 in a fight, or when the sheet changed meanwhile."""
        _require_operator(request)
        target = _whose(request, body.get("participant"))
        _reject_foreign_scope(request, campaign_id)
        if deps.award is None:
            raise HTTPException(status_code=501, detail="awards not enabled")
        data = _require(body, "award")
        if not isinstance(data, dict):
            raise HTTPException(status_code=400, detail="award must be an object")
        from uro_core.characters import ChoiceError

        try:
            async with await _writing(campaign_id):
                return await deps.award(campaign_id, target, data)
        except CharSpecError as exc:
            raise _spec_refused(exc) from exc
        except ChoiceError as exc:
            raise HTTPException(status_code=409, detail=_why(exc)) from exc
        except KeyError as exc:
            raise HTTPException(status_code=404, detail=_why(exc)) from exc

    @app.post("/campaigns/{campaign_id}/character/choices/{choice_id}", **_out(S.CharacterOut))
    async def answer_campaign_choice(
        campaign_id: str,
        choice_id: str,
        request: Request,
        body: dict[str, Any] = Body(...),  # noqa: B008
    ) -> dict[str, Any]:
        """Answer a choice the ruleset left on your character (D-113): `{answer, participant?}`.
        The ruleset checks it (a 400 with `problems` if refused) and the new sheet commits; a sheet
        that changed since it was read is a 409. Not a beat. Self-or-operator, like the read."""
        target = _whose(request, body.get("participant"))
        _reject_foreign_scope(request, campaign_id)
        if deps.answer_choice is None:
            raise HTTPException(status_code=501, detail="choices not enabled")
        answer = body.get("answer", {})
        if not isinstance(answer, dict):
            raise HTTPException(status_code=400, detail="answer must be an object")
        from uro_core.characters import ChoiceError

        try:
            async with await _writing(campaign_id):
                return await deps.answer_choice(campaign_id, target, choice_id, answer)
        except CharSpecError as exc:
            raise _spec_refused(exc) from exc
        except ChoiceError as exc:
            raise HTTPException(status_code=409, detail=_why(exc)) from exc
        except KeyError as exc:
            raise HTTPException(status_code=404, detail=_why(exc)) from exc

    @app.get("/campaigns/{campaign_id}/encounter", **_out(S.EncounterStatus))
    async def campaign_encounter(campaign_id: str, request: Request) -> dict[str, Any]:
        """The fight waiting on a player's choice, in a campaign that plays fights turn by turn
        (D-112): whose turn it is and the legal actions (kind and targets) to send as an intent's
        `action`. A player sees the fight their own character is in; an operator, any
        participant's (`?participant=`) or the campaign's first. `{encounter: null}` when none."""
        if deps.store is not None:
            await _campaign(request, campaign_id)
        else:
            _auth(request)
            _reject_foreign_scope(request, campaign_id)
        if deps.fight_status is None:
            raise HTTPException(status_code=501, detail="encounters not enabled")
        _, caller, admin = _scope(request)
        who = request.query_params.get("participant") if admin else caller
        from uro_core.pipeline.encounter import ChoiceRefused as _Refused

        try:
            return {"encounter": await deps.fight_status(campaign_id, who)}
        except _Refused as exc:  # a fight begun under another ruleset
            raise HTTPException(status_code=409, detail=_why(exc)) from exc
        except KeyError as exc:
            raise HTTPException(status_code=404, detail="no such campaign") from exc

    @app.post("/campaigns/{campaign_id}/encounter/abandon", **_out(S.FightAbandoned))
    async def abandon_campaign_encounter(
        campaign_id: str,
        request: Request,
        body: dict[str, Any] = Body(default={}),  # noqa: B008
    ) -> dict[str, Any]:
        """End a fight played turn by turn without deciding it (D-114): the combatants keep their
        sheets as the fight left them, nobody wins, is wounded or looted, and the world's rules
        react. `{participant?}` picks whose fight (default: the campaign's first). OPERATOR-only:
        closing a fight is the game's call (a client offers it to its player as it sees fit).
        `{encounter_id: null}` when no fight was open."""
        _require_operator(request)
        if deps.abandon_fight is None:
            raise HTTPException(status_code=501, detail="encounters not enabled")
        who = body.get("participant")
        if who is not None and not isinstance(who, str):
            raise HTTPException(status_code=400, detail="participant must be a string")
        from uro_core.pipeline.encounter import ChoiceRefused as _Refused

        try:
            async with await _writing(campaign_id):
                encounter_id = await deps.abandon_fight(campaign_id, who)
        except KeyError as exc:
            raise HTTPException(status_code=404, detail="no such campaign") from exc
        except _Refused as exc:  # a turn landed meanwhile, or another ruleset's fight
            raise HTTPException(status_code=409, detail=_why(exc)) from exc
        if encounter_id is not None:
            await hub.publish(
                campaign_id, {"type": "encounter_abandoned", "encounter_id": encounter_id}
            )
        return {"encounter_id": encounter_id}

    @app.get("/campaigns/{campaign_id}/character", **_out(S.CharacterOut))
    async def campaign_character(campaign_id: str, request: Request) -> dict[str, Any]:
        """Your own character in this campaign (D-112): its sheet as the ruleset shapes it, what it
        holds, and whether its build may still change. A player reads only their own (an operator
        may pass `?participant=`); nothing of anyone else's."""
        target = _whose(request, request.query_params.get("participant"))
        store = _mgmt()
        campaign = await store.get_campaign(campaign_id)
        if campaign is None:
            raise HTTPException(status_code=404, detail="no such campaign")
        _reject_foreign_scope(request, campaign_id)
        from uro_core.characters import own_character

        try:
            return (await own_character(store, campaign, target)).model_dump()
        except KeyError as exc:
            raise HTTPException(status_code=404, detail=_why(exc)) from exc

    @app.patch("/campaigns/{campaign_id}/character", **_out(S.CharacterOut))
    async def rebuild_campaign_character(
        campaign_id: str,
        request: Request,
        body: dict[str, Any] = Body(...),  # noqa: B008
    ) -> dict[str, Any]:
        """Replace your character's build (`spec`) and/or `name` until the story starts: until the
        first beat after the character was bound (D-112). A refused spec is a 400 with its problems;
        after the first beat, a 409 saying why. Self-or-operator (`participant`)."""
        target = _whose(request, body.get("participant"))
        store = _mgmt()
        campaign = await store.get_campaign(campaign_id)
        if campaign is None:
            raise HTTPException(status_code=404, detail="no such campaign")
        _reject_foreign_scope(request, campaign_id)
        name = body.get("name")
        if name is not None and not isinstance(name, str):
            raise HTTPException(status_code=400, detail="name must be a string")
        from uro_core.characters import CharacterFrozen, rebuild_character

        try:
            async with await _writing(campaign_id):
                view = await rebuild_character(
                    store,
                    campaign,
                    target,
                    spec=_spec_field(body),
                    name=name,
                    holdings=body.get("holdings"),
                )
        except CharSpecError as exc:
            raise _spec_refused(exc) from exc
        except CharacterFrozen as exc:
            raise HTTPException(status_code=409, detail=_why(exc)) from exc
        except KeyError as exc:
            raise HTTPException(status_code=404, detail=_why(exc)) from exc
        except ValueError as exc:  # the campaign's ruleset can't be built here (review)
            raise HTTPException(status_code=400, detail=_why(exc)) from exc
        return view.model_dump()

    @app.get("/campaigns/{campaign_id}/roster", **_out(S.Roster))
    async def campaign_roster(campaign_id: str, request: Request) -> dict[str, Any]:
        await _campaign(request, campaign_id)
        store = _mgmt()
        return {"pcs": await store.campaign_pcs(campaign_id)}

    @app.get("/campaigns/{campaign_id}/state", **_out(S.CampaignState))
    async def campaign_state(campaign_id: str, request: Request) -> dict[str, Any]:
        c = await _campaign(request, campaign_id)
        _, _, admin = _scope(request)  # operator tier decides which sections are readable
        store = _mgmt()
        raw = request.query_params.get("sections") or "actors,threads,places,factions"
        sections = raw.split(",")
        # D-117: `scope=story` narrows the scene sections to what the branch's told story has
        # shown (people and places a beat named or made, threads not dormant), so a player's client
        # needn't read the whole world to draw a panel. The default stays the whole branch.
        scope = request.query_params.get("scope") or "world"
        if scope not in SCOPES:
            raise HTTPException(status_code=400, detail=f"scope is one of {', '.join(SCOPES)}")
        # D-45 epistemic boundary: a PLAYER may read only the non-omniscient scene sections; the
        # omniscient projections (claims' truth values, hidden beliefs, sheets/items/edges/counters)
        # are operator-only observability (holistic review — the previous any-authed pass leaked the
        # raw truth-tagged log, the exact bypass D-45's rider named). Operators read anything.
        if not admin:
            forbidden = [s for s in sections if s not in _PLAYER_SAFE_SECTIONS]
            if forbidden:
                raise HTTPException(
                    status_code=403,
                    detail=f"operator token required for: {', '.join(sorted(forbidden))}",
                )
        try:
            # query_across raises on an unknown section (typo-loud, B5) — a client typo is bad
            # INPUT → 400, matching every mutating endpoint (not a bare 500).
            if scope == "story":
                state = await story_state(store, c.branch_id, sections)
            else:
                state = (await store.query_across([c.branch_id], sections)).get(c.branch_id, {})
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=_why(exc)) from exc
        if not admin:  # an NPC's build and danger word are hidden values (D-46, D-112 review)
            for row in state.get("actors", []):
                row.pop("spec", None)
                row.pop("threat", None)
        return {"branch_id": c.branch_id, "scope": scope, "state": state}

    @app.delete("/campaigns/{campaign_id}", **_out(S.Removed))
    async def delete_campaign_endpoint(campaign_id: str, request: Request) -> dict[str, Any]:
        """Remove a campaign and its branch (D-99, `uro campaign delete`). OPERATOR-only. A
        campaign on its world's `main`, or sharing its branch, → 400 (the detail says why)."""
        _require_operator(request)
        from uro_core.timeline.removal import delete_campaign

        try:
            removed = await delete_campaign(_mgmt(), campaign_id)
        except KeyError as exc:
            raise HTTPException(status_code=404, detail="no such campaign") from exc
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=_why(exc)) from exc
        await _close_campaign_sockets({campaign_id})
        return {"removed": removed}

    @app.get("/campaigns/{campaign_id}/pacing", **_out(S.PacingOut))
    async def campaign_pacing(campaign_id: str, request: Request) -> dict[str, Any]:
        """Which live plots have gone quiet and the one the next beat would name (D-95). Thread
        stakes are player-safe, like the `threads` state section."""
        c = await _campaign(request, campaign_id)
        store = _mgmt()
        from uro_core.pipeline.pacing import pacing_report

        return (await pacing_report(store, c.branch_id)).model_dump()

    @app.get("/campaigns/{campaign_id}/chronicle", **_out(S.Chronicle))
    async def campaign_chronicle(campaign_id: str, request: Request) -> dict[str, Any]:
        """The campaign's recent beats, oldest first (`?limit=`, default 20): each one's words and
        what its commit said (D-115): `checks` (a check's `player_view` only on the acting
        player's own character, as the play channel sends it), `mode`, `created` and
        `threads_changed`. Read from the branch's history, so a What if tells its story's past
        the same way."""
        c = await _campaign(request, campaign_id)
        store = _mgmt()
        limit = _parse_limit(request, 20)
        records = for_players(await store.beat_records(c.branch_id, limit))
        return {"beats": [_chronicle_beat(r) for r in records]}

    _MAX_TIMESKIP_DAYS = 100 * 365  # cap the in-fiction jump (a runaway skip fires N agenda rounds)

    @app.post("/campaigns/{campaign_id}/threads/{thread_id}/state", **_out(S.ThreadStateSet))
    async def campaign_thread_state(
        campaign_id: str,
        thread_id: str,
        request: Request,
        body: dict[str, Any] = Body(...),  # noqa: B008
    ) -> dict[str, Any]:
        """The game moves a plot through its lifecycle (D-102, `uro campaign thread-state`): one
        ThreadStateChanged commit, then the world's rules react. OPERATOR-only (D-44): a structural
        write on the shared campaign branch, like a time-skip."""
        _require_operator(request)
        _reject_foreign_scope(request, campaign_id)
        if deps.set_thread_state is None:
            raise HTTPException(status_code=501, detail="thread state not enabled")
        state = _require(body, "state")
        if not isinstance(state, str):
            raise HTTPException(status_code=400, detail="state must be a string")
        async with await _writing(campaign_id):
            return await deps.set_thread_state(campaign_id, thread_id, state)

    @app.post("/campaigns/{campaign_id}/time-skip", **_out(S.TimeSkipped))
    async def campaign_time_skip(
        campaign_id: str,
        request: Request,
        body: dict[str, Any] = Body(...),  # noqa: B008
    ) -> dict[str, Any]:
        # OPERATOR-only (D-46, refining D-44): a time-skip commits TimeAdvanced + fires downtime
        # agenda rules (belief/edge/rumor churn) on the SHARED campaign branch — the same structural
        # timeline write as the operator-only fork time-skip + end_campaign (holistic review).
        _require_operator(request)
        _reject_foreign_scope(request, campaign_id)
        if deps.advance_time is None:
            raise HTTPException(status_code=501, detail="time-skip not enabled")
        try:
            days = int(_require(body, "days"))
        except (TypeError, ValueError) as exc:
            raise HTTPException(status_code=400, detail="days must be an integer") from exc
        if days <= 0:  # store.time_skip rejects this deeper (a 500); catch it here as bad input
            raise HTTPException(status_code=400, detail="days must be a positive integer")
        if days > _MAX_TIMESKIP_DAYS:
            raise HTTPException(status_code=400, detail=f"days must be <= {_MAX_TIMESKIP_DAYS}")
        # `downtime: false` passes the days in play instead (D-80): no ruleset rest, no adaptation
        # header — what a game uses when it, not a skip, decides that time went by
        downtime = body.get("downtime", True)
        if not isinstance(downtime, bool):
            raise HTTPException(status_code=400, detail="downtime must be true or false")
        try:
            async with await _writing(campaign_id):
                return await deps.advance_time(campaign_id, days, downtime)
        except KeyError as exc:  # removed since it was looked up
            raise HTTPException(status_code=404, detail=_why(exc)) from exc

    @app.post("/campaigns/{campaign_id}/dry-run", **_out(S.DryRun))
    async def dry_run_beat(
        campaign_id: str,
        request: Request,
        body: dict[str, Any] = Body(...),  # noqa: B008
    ) -> dict[str, Any]:
        """Dry-run a beat: run the full pipeline and return the events it WOULD commit, writing
        NOTHING (BE-5, mirrors `uro dry-run`). For who may play here, like the play channel. Its
        dice are its own, not the ones the real beat will roll (D-140). INTENT-ONLY (no client
        `plan=`, D-37). Acting PC = the token's participant (an operator without one: the solo
        PC)."""
        if deps.store is not None:
            await _campaign(request, campaign_id)
        else:
            _auth(request)
            _reject_foreign_scope(request, campaign_id)
        if deps.preview_beat is None:
            raise HTTPException(status_code=501, detail="dry-run not enabled")
        intent = str(_require(body, "intent"))
        if not intent.strip():
            raise HTTPException(status_code=400, detail="intent must be non-empty")
        if (problem := _too_long(intent)) is not None:
            raise HTTPException(status_code=400, detail=problem)
        _, participant, admin = _scope(request)  # token → acting participant (non-None)
        try:
            events = await deps.preview_beat(campaign_id, participant or "", intent)
        except UnboundParticipantError as exc:  # their character was released: nobody to act as
            raise HTTPException(status_code=403, detail=_NO_CHARACTER) from exc
        except (ValueError, KeyError) as exc:
            # ValueError: a ruleset this build doesn't have. KeyError: an unbound router
            # role (a residual incomplete-registry gap) → clean 400, not a raw 500.
            raise HTTPException(status_code=400, detail=_why(exc)) from exc
        if not admin and deps.store is not None:
            mine = await deps.store.pc_for_participant(campaign_id, participant or "")
            events = _redact_for_player(events, mine)
        return {"events": events}

    @app.get("/campaigns/{campaign_id}/consistency", **_out(S.Consistency))
    async def campaign_consistency(campaign_id: str, request: Request) -> dict[str, Any]:
        """The narrator contradiction-survival proxy (T2, BE-5, `uro consistency`). A plain
        any-authed read — a metric count, not omniscient truth. `ratio` = consistent/total
        (1.0 when there are no claims yet)."""
        c = await _campaign(request, campaign_id)
        store = _mgmt()
        consistent, total = await store.fact_consistency(c.branch_id)
        return {
            "consistent": consistent,
            "total": total,
            "ratio": consistent / total if total else 1.0,
        }

    @app.post("/campaigns/{campaign_id}/end", **_out(S.MarkerOut))
    async def end_campaign_endpoint(
        campaign_id: str,
        request: Request,
        body: dict[str, Any] = Body(...),  # noqa: B008
    ) -> dict[str, Any]:
        """End a campaign: release its PCs to NPCs and mark + snapshot the closing commit as a fork
        root (BE-9, `uro campaign end`). OPERATOR-only (D-44 — a timeline lifecycle write). Body:
        `{marker, outcome?}`."""
        _require_operator(request)
        store = _mgmt()
        if await store.get_campaign(campaign_id) is None:
            raise HTTPException(status_code=404, detail="no such campaign")
        marker = _require(body, "marker")
        try:
            async with await _writing(campaign_id):
                m = await store.end_campaign(
                    campaign_id, marker, outcome=str(body.get("outcome") or "")
                )
        except (ValueError, KeyError) as exc:  # dup marker name / already ended = bad input
            raise HTTPException(status_code=400, detail=_why(exc)) from exc
        return m.model_dump()

    @app.get("/campaigns/{campaign_id}/codex", **_out(S.Codex))
    async def list_codex(campaign_id: str, request: Request) -> dict[str, Any]:
        """A participant's out-of-world notes for this campaign's world (BE-9, `uro codex list`).
        SELF-or-admin (D-39): a caller reads their OWN codex; an operator may read another's
        (`?participant=`). The codex is world-scoped and fork-surviving (D-36); never canon."""
        c = await _campaign(request, campaign_id)
        store = _mgmt()
        _, caller, admin = _scope(request)
        target = request.query_params.get("participant") or caller
        if target != caller and not admin:
            raise HTTPException(
                status_code=403, detail="can only read your own codex (or as operator)"
            )
        notes = await store.participant_notes(target or "", c.world_id)
        return {"participant": target, "notes": [n.model_dump() for n in notes]}

    @app.post("/campaigns/{campaign_id}/codex", **_out(S.Noted))
    async def add_codex(
        campaign_id: str,
        request: Request,
        body: dict[str, Any] = Body(...),  # noqa: B008
    ) -> dict[str, Any]:
        """Record an out-of-world player note that SURVIVES a fork (BE-9, `uro codex add`; D-36).
        SELF-or-admin (D-39). Body: `{text, participant?, key?, pinned?, refs?}`. Never canon, never
        an NPC belief — surfaces only to the narrator as the player's private recollection."""
        c = await _campaign(request, campaign_id)
        store = _mgmt()
        text = str(_require(body, "text"))
        if (problem := _too_long(text)) is not None:
            raise HTTPException(status_code=400, detail=problem)
        _, caller, admin = _scope(request)
        target = str(body.get("participant") or caller or "")
        if target != caller and not admin:
            raise HTTPException(
                status_code=403, detail="can only write your own codex (or as operator)"
            )
        if "/" in str(body.get("key") or ""):
            # a key is a path segment where a note is removed (D-134): one with a slash in it
            # could be added and never reached
            raise HTTPException(status_code=400, detail="a key can't contain '/'")
        key = await store.participant_remember(
            target,
            c.world_id,
            text,
            key=body.get("key"),
            pinned=bool(body.get("pinned", False)),
            entity_refs=body.get("refs") or [],
        )
        return {"participant": target, "key": key}

    @app.delete("/campaigns/{campaign_id}/codex/{key}", **_out(S.Noted))
    async def remove_codex(campaign_id: str, key: str, request: Request) -> dict[str, Any]:
        """Remove one out-of-world player note by its key (`uro codex remove`; D-134).
        SELF-or-admin (D-39): a caller removes their OWN note; an operator may remove another's
        (`?participant=`). 404 when that participant has no note by that key in this campaign's
        world. A note is no event: nothing told is changed."""
        c = await _campaign(request, campaign_id)
        store = _mgmt()
        _, caller, admin = _scope(request)
        target = request.query_params.get("participant") or caller or ""
        if target != caller and not admin:
            raise HTTPException(
                status_code=403, detail="can only remove your own notes (or as operator)"
            )
        if not await store.participant_forget(target, c.world_id, key):
            raise HTTPException(status_code=404, detail="no such note")
        return {"participant": target, "key": key}

    @app.websocket("/campaigns/{campaign_id}/play")
    async def play(ws: WebSocket, campaign_id: str) -> None:
        # Auth (docs/08 token mode): ?token=… → participant_id. A refusal is a close code AFTER
        # accept (D-107): closed before it, the ASGI server answers the handshake with a bare HTTP
        # 403, so a browser saw 1006 and no client ever got 4401/4403/4404. Nothing is sent or
        # read on a refused socket before it closes.
        if not _origin_allowed(ws, cors_origins):
            logger.warning(
                "refused a play socket from %s: allow it with --cors-origin", ws.headers["origin"]
            )
            await _refuse(ws, 4403)
            return
        token = ws.query_params.get("token", "")
        participant = deps.resolve_participant(token)
        if participant is None:
            await _refuse(ws, 4401)  # unauthorized
            return
        if not await deps.campaign_exists(campaign_id):
            await _refuse(ws, 4404)  # no such campaign
            return
        # A MINTED token is scoped to the campaign it was minted for (D-39 review): reject it on a
        # DIFFERENT campaign's play channel — else a token authenticates its participant server-wide
        # and could drive another campaign's PC (cross-campaign hijack). Static operator/legacy
        # --token creds are intentionally server-wide (token_campaign → None) and unaffected.
        tok_campaign = deps.token_campaign(token) if deps.token_campaign is not None else None
        if tok_campaign is not None and tok_campaign != campaign_id:
            await _refuse(ws, 4403)  # token not valid for this campaign
            return
        operator = deps.is_admin(token) if deps.is_admin is not None else False
        if not operator and not await _has_seat(token, participant, campaign_id):
            await _refuse(ws, 4403)  # no character here: nothing to play, no story to read (D-141)
            return
        try:
            await ws.accept()
        except RuntimeError:
            # The client left during the handshake (a page navigating away, a dev build mounting
            # twice): nothing was set up, and there is nothing to log.
            return
        live_sockets.add((token, ws, campaign_id))
        # Everything fallible (a DB round-trip in pc_seats) runs INSIDE the try, so a transient
        # failure can't orphan the hub subscription / turn-roster entry (D-39 review: an unguarded
        # pre-try failure leaked the queue forever). The finally cleans up whatever was set up.
        queue: asyncio.Queue[dict[str, Any]] | None = None
        forward: asyncio.Task[None] | None = None
        joined = False
        try:
            queue = hub.subscribe(campaign_id)
            # Seed the arbiter's ring in DURABLE bind order (D-39, G-18) so reconnect/restart re-
            # forms the SAME order regardless of connect race; None (fake-deps/no store) → append.
            seats = await deps.store.pc_seats(campaign_id) if deps.store is not None else None
            await arb.note_joined(campaign_id, participant, seats)  # add to the turn roster (OQ-7)
            await _pass_a_turn_that_cant_be_used(deps, arb, campaign_id)
            joined = True
            await hub.publish(
                campaign_id, {"type": "participant_joined", "participant_id": participant}
            )
            forward = asyncio.create_task(_forward(ws, queue))  # fan hub → this socket
            while True:
                msg, problem = await _receive_frame(ws)
                # A revoke closes the revoked player's sockets (`_close_revoked_sockets`); this
                # per-message re-check is the backstop for a message already in flight.
                if deps.resolve_participant(token) != participant:
                    await ws.close(code=4401)
                    break
                mtype = msg.get("type")
                if problem is None and mtype not in _CLIENT_FRAMES:
                    problem = f"unknown frame type {mtype!r}: one of {', '.join(_CLIENT_FRAMES)}"
                if problem is not None:  # to the sender alone: nobody else did anything
                    queue.put_nowait({"type": "error", "reason": problem, **_echo(msg.get("id"))})
                    continue
                if mtype == "intent":
                    action = msg.get("action")  # D-112: a choice on a fight turn
                    # D-130: what the game says bears on this turn's checks. It moves dice, so
                    # only an operator's connection may send it (a game's own server, never a
                    # player's token), and a bad one refuses the turn: nothing is run without it.
                    modifiers = msg.get("modifiers")
                    if modifiers is not None:
                        from uro_core.pipeline.mechanics import check_modifiers

                        try:
                            if not operator:
                                raise ValueError("modifiers are an operator's to send")
                            modifiers = check_modifiers(modifiers) or None
                        except ValueError as exc:
                            await hub.publish(
                                campaign_id,
                                {
                                    "type": "intent_rejected",
                                    "participant_id": participant,
                                    "text": str(msg.get("text", "")),
                                    "reason": str(exc),
                                    **_echo(msg.get("id")),
                                },
                            )
                            continue
                    await _run_and_broadcast(
                        deps,
                        arb,
                        hub,
                        campaign_id,
                        participant,
                        str(msg.get("text", "") or _action_text(action)),
                        msg.get("id"),
                        action if isinstance(action, dict) else None,
                        modifiers,
                    )
                elif mtype == "choose":  # D-113: answer a choice left on your own character
                    await _answer_choice(deps, hub, campaign_id, participant, msg)
                elif mtype == "table_talk":
                    # The NON-CANON coordination lane (D-38): out-of-world debate/proposals. It only
                    # calls hub.publish and returns — it NEVER reaches _run_and_broadcast → run_beat
                    # → append_beat, so by CONSTRUCTION it cannot move the branch head or mint an
                    # event. This structural guarantee (not a policy) lets the party propose,
                    # debate, and vote without burning a canonical beat.
                    talk = str(msg.get("text", ""))
                    if (long := _too_long(talk)) is not None:
                        queue.put_nowait({"type": "error", "reason": long, **_echo(msg.get("id"))})
                    elif talk.strip():
                        await hub.publish(
                            campaign_id,
                            {"type": "table_talk", "participant_id": participant, "text": talk},
                        )
                elif mtype == "vote":
                    # A consensus/vote arbiter (D-38, G-11) tallies votes in session-only state and
                    # broadcasts the running tally on the non-canon lane; a DECIDED vote is
                    # announced but still enacted as an ordinary beat by the turn-holder
                    # (take_pending deferred). If THIS server's arbiter has no vote shape, say so
                    # rather than silently swallow it (D-38 review) — the CLI advertises /vote
                    # unconditionally and can't know the server's arbiter.
                    choice = str(msg.get("choice", ""))[:MAX_TEXT_CHARS]
                    if not isinstance(arb, VoteCoordinator):
                        await hub.publish(
                            campaign_id,
                            {"type": "vote_unsupported", "participant_id": participant},
                        )
                    elif choice.strip():
                        outcome = await arb.cast_vote(campaign_id, participant, choice)
                        await hub.publish(
                            campaign_id,
                            {
                                "type": "vote_tally",
                                "participant_id": participant,
                                "choice": choice,
                                "tally": outcome.tally,
                            },
                        )
                        if outcome.decided is not None:
                            await hub.publish(
                                campaign_id,
                                {"type": "vote_decided", "choice": outcome.decided},
                            )
        except WebSocketDisconnect:
            pass
        except RuntimeError:
            # Reading from or writing to a socket whose client has gone raises this, not a
            # WebSocketDisconnect, when the close raced the call: the handshake never finished, or
            # a frame sent to the departed client already marked this side closed (the forwarder's
            # send fails first, then the next read finds the socket shut). Anything else, on a
            # socket open at both ends, is a real fault.
            both_open = (
                ws.client_state == WebSocketState.CONNECTED
                and ws.application_state == WebSocketState.CONNECTED
            )
            if both_open:
                raise
        finally:
            live_sockets.discard((token, ws, campaign_id))
            if forward is not None:
                forward.cancel()
            if queue is not None:
                hub.unsubscribe(campaign_id, queue)
            if joined:  # only tear down a roster entry we created (guards a pre-join failure)
                await arb.note_left(campaign_id, participant)  # drop from the turn roster (OQ-7)
                await _pass_a_turn_that_cant_be_used(deps, arb, campaign_id)
                # A departure can COMPLETE a pending vote round — the last holdout LEFT instead of
                # voting — which cast_vote never re-checks (D-38 review). Recompute and announce it,
                # else the round would silently never resolve.
                if isinstance(arb, VoteCoordinator):
                    pending = await arb.resolve_pending(campaign_id)
                    if pending is not None and pending.decided is not None:
                        await hub.publish(
                            campaign_id, {"type": "vote_decided", "choice": pending.decided}
                        )
                await hub.publish(
                    campaign_id, {"type": "participant_left", "participant_id": participant}
                )

    # `/openapi.json` also says what every route takes (`uro_server.inputs`): the handlers read
    # their inputs by hand, so FastAPI alone would publish none of them.
    def _openapi() -> dict[str, Any]:
        if app.openapi_schema is None:
            from fastapi.openapi.utils import get_openapi

            from uro_server.inputs import document_inputs

            app.openapi_schema = document_inputs(
                get_openapi(title=app.title, version=app.version, routes=app.routes)
            )
        return app.openapi_schema

    app.openapi = _openapi  # type: ignore[method-assign]
    return app


# A player who may still read a story they no longer have a character in tried to play it.
_NO_CHARACTER = "you have no character in this story now; join it to play"

_CLIENT_FRAMES = ("intent", "choose", "table_talk", "vote")


def _echo(frame_id: object) -> dict[str, str]:
    """A client's own id for a frame, as the frames that settle it carry it back."""
    return {"intent_id": frame_id[:64]} if isinstance(frame_id, str) and frame_id else {}


def _origin_allowed(ws: WebSocket, allowed: list[str] | None) -> bool:
    """Whether a page may open a play socket (D-141). CORS doesn't cover WebSockets, so without
    this any web page open on this machine could play through a server whose token it guesses (the
    default is `local`). No Origin: not a browser. Its own origin, and those given, may."""
    origin = ws.headers.get("origin")
    if not origin or "*" in (allowed or ()) or origin in (allowed or ()):
        return True
    return origin.partition("://")[2] == ws.headers.get("host")


async def _receive_frame(ws: WebSocket) -> tuple[dict[str, Any], str | None]:
    """The client's next frame, and what is wrong with it if it can't be read."""
    message = await ws.receive()
    if message["type"] == "websocket.disconnect":
        raise WebSocketDisconnect(message.get("code", 1000), message.get("reason"))
    raw = message.get("text")
    try:
        frame = json.loads(raw if raw is not None else message.get("bytes") or b"")
    except (ValueError, RecursionError):  # (a UnicodeDecodeError is a ValueError)
        return {}, "a frame is a JSON object; this isn't JSON"
    if not isinstance(frame, dict):
        return {}, "a frame is a JSON object with a `type`"
    if _unwritable(frame):
        return {}, "a frame's text can't hold a NUL or half of a surrogate pair"
    return frame, None


def _unwritable(value: Any) -> bool:
    """Whether a JSON value holds text that can't be sent on or stored: a lone surrogate has no
    UTF-8, and one frame with it ended every socket's forwarding; Postgres keeps no NUL."""
    left = [value]
    while left:
        v = left.pop()
        if isinstance(v, dict):
            left += [*v.keys(), *v.values()]
        elif isinstance(v, list):
            left += v
        elif isinstance(v, str) and any(c == "\0" or "\ud800" <= c <= "\udfff" for c in v):
            return True
    return False


async def _branch_lock(deps: ServerDeps, hub: SessionHub, campaign_id: str) -> asyncio.Lock:
    """The lock of a campaign's branch (`hub.beat_lock`), for the socket's writers."""
    campaign = await deps.store.get_campaign(campaign_id) if deps.store is not None else None
    return hub.beat_lock(campaign.branch_id if campaign is not None else campaign_id)


async def _forward(ws: WebSocket, queue: asyncio.Queue[dict[str, object]]) -> None:
    """Pump this connection's queue to its socket until cancelled."""
    while True:
        message = await queue.get()
        if ws.application_state != WebSocketState.CONNECTED:
            return
        await ws.send_json(message)


async def _answer_choice(
    deps: ServerDeps, hub: SessionHub, campaign_id: str, participant: str, msg: dict[str, Any]
) -> None:
    """A `choose` frame (D-113): answer one of the choices left on the sender's own character.
    Not a beat: no turn is taken or passed. Settled by `choice_answered` or `choice_refused`."""
    echo = _echo(msg.get("id"))
    if deps.answer_choice is None:
        await hub.publish(
            campaign_id,
            {"type": "choice_refused", "participant_id": participant, "reason": "not enabled"}
            | echo,
        )
        return
    choice_id, answer = msg.get("choice_id"), msg.get("answer")
    try:
        async with await _branch_lock(deps, hub, campaign_id):
            view = await deps.answer_choice(
                campaign_id, participant, str(choice_id or ""), answer if answer is not None else {}
            )
    except CharSpecError as exc:
        await hub.publish(
            campaign_id,
            {
                "type": "choice_refused",
                "participant_id": participant,
                "reason": str(exc),
                "problems": [p.model_dump() for p in exc.problems],
            }
            | echo,
        )
        return
    except (ValueError, KeyError) as exc:  # the sheet changed meanwhile, or no character
        await hub.publish(
            campaign_id,
            {
                "type": "choice_refused",
                "participant_id": participant,
                "reason": str(exc.args[0] if exc.args else exc),
                "problems": [],
            }
            | echo,
        )
        return
    await hub.publish(
        campaign_id,
        {
            "type": "choice_answered",
            "participant_id": participant,
            "choice_id": choice_id,
            "choices": view["choices"],
        }
        | echo,
    )


def _redact_for_player(events: list[dict[str, Any]], own_pc: str | None) -> list[dict[str, Any]]:
    """A dry-run's would-be events as a player may see them (D-46, D-112 review): another actor's
    sheet, a check's player-safe numbers for anyone but the player's own character, and a fight's
    recorded combatants (every sheet and holding) are the operator log's, not the player's."""
    out: list[dict[str, Any]] = []
    for e in events:
        kind, payload = e.get("event_type"), dict(e.get("payload") or {})
        if kind == "SheetUpdated" and payload.get("actor_id") != own_pc:
            continue
        if kind == "CheckResolved" and payload.get("actor_id") != own_pc:
            payload.pop("player_view", None)
        if kind == "EncounterStarted":
            payload.pop("combatants", None)
        out.append({**e, "payload": payload})
    return out


def _action_text(action: Any) -> str:
    """The words a fight-turn action stands for, when a client sends no text with it (D-112)."""
    if not isinstance(action, dict) or not action.get("kind"):
        return ""
    target = action.get("target_id")
    return f"{action['kind']} {target}" if target else str(action["kind"])


def _turn_choice(action: dict[str, Any] | None) -> TurnChoice | None:
    """A socket's `action` as the engine's TurnChoice; a malformed one is refused like an illegal
    action, with no legal actions to offer (the client sent something unreadable)."""
    if action is None:
        return None
    try:
        return TurnChoice.model_validate(action)
    except ValueError as exc:
        raise ChoiceRefused(f"an action is {{kind, target_id?, data?}}: {exc}") from exc


def _chronicle_beat(record: BeatRecord) -> dict[str, Any]:
    """A beat record as the chronicle returns it: the beat's own fields, then its commit's."""
    return {**record.beat.model_dump(), **record.model_dump(exclude={"beat"})}


def _beat_details(result: BeatResult) -> dict[str, object]:
    """What `beat_committed` carries beside the narration (D-98), sent to every seat: each check's
    ruleset-graded outcome (not its trace, which may carry sheet values, D-46), the acting
    player's suggestions, the beat's mode, the in-fiction day after it, and the entities it made
    (no claims: their truth is operator-only, D-45)."""
    return {
        "checks": [c.model_dump(exclude_none=True) for c in result.outcomes],
        "suggestions": list(result.suggestions),
        "mode": result.mode,
        "world_day": result.world_day,
        "created": [c.model_dump() for c in result.created],
        "threads_changed": [t.model_dump() for t in result.threads_changed],  # D-103
        # D-122: the game's cues the narration showed; a report, nothing was changed for one
        "cues": [c.model_dump() for c in result.cues],
        # D-143: what the turn went without because a model call failed ([] when all went well)
        "degraded": list(result.degraded),
        # D-112: the fight this beat left waiting on a player's choice, or null
        "encounter": result.encounter.model_dump() if result.encounter is not None else None,
        # D-113: choices the ruleset left on the acting player's character (for `participant_id`)
        "choices": [c.model_dump() for c in result.choices],
    }


async def _pass_a_turn_that_cant_be_used(
    deps: ServerDeps, arbiter: TurnArbiter, campaign_id: str
) -> None:
    """Move the table's turn on while its holder is in a fight that waits on someone else (D-115):
    that holder can do nothing with it, and the players outside the fight would wait for a move
    that can't come. Checked whenever the fight or the table may have moved (a beat committed, a
    refusal, a player gone). At most once round the table: when everyone seated is in a fight
    that waits on someone absent, the turn comes back to where it was. An arbiter that doesn't
    say who holds its turn is left alone."""
    holder_of = getattr(arbiter, "holder", None)
    if deps.fight_status is None or not callable(holder_of):
        return
    seen: set[str] = set()
    while True:
        holder = holder_of(campaign_id)
        if holder is None or holder in seen:
            return
        seen.add(holder)
        try:
            wait = await deps.fight_status(campaign_id, holder)
        except Exception:
            logger.warning("fight status failed for %s on %s", holder, campaign_id, exc_info=True)
            return
        if wait is None or wait.get("participant_id") in (None, holder):
            return
        await arbiter.beat_committed(campaign_id, holder, "")


async def _fight_waits_on(deps: ServerDeps, campaign_id: str, participant: str) -> bool:
    """Whether an open fight waits on this participant's own character (D-114)."""
    if deps.fight_status is None:
        return False
    try:
        wait = await deps.fight_status(campaign_id, participant)
    except Exception:  # a fault here must not take the socket down: the table's answer stands
        logger.warning("fight status failed for %s on %s", participant, campaign_id, exc_info=True)
        return False
    return wait is not None and wait.get("participant_id") == participant


async def _run_and_broadcast(
    deps: ServerDeps,
    arbiter: TurnArbiter,
    hub: SessionHub,
    campaign_id: str,
    participant: str,
    text: str,
    intent_id: object = None,
    action: dict[str, Any] | None = None,
    modifiers: dict[str, Any] | None = None,
) -> None:
    """Admit the intent, run the beat, and broadcast its narration + commit to the whole session
    (docs/08 broadcast-shaped output) — so every connected client sees the SAME beat. A client's
    optional intent `id` is echoed as `intent_id` on the frames that settle it, so the sender can
    tell its own outcome from another player's identical text (review)."""
    echo = _echo(intent_id)
    problem = "say what you do: the intent is empty" if not text.strip() else _too_long(text)
    if problem is not None:
        await hub.publish(
            campaign_id,
            {
                "type": "intent_rejected",
                "participant_id": participant,
                "text": text[:200],
                "reason": problem,
                **echo,
            },
        )
        return
    decision = await arbiter.admit(campaign_id, participant, text)
    # D-114: a fight has its own turn order. A player whose character the fight waits on plays
    # that turn whoever holds the table's turn; the table's turn passes only when its holder acts.
    holds_turn = decision == AdmitDecision.ADMITTED
    if (
        not holds_turn
        and action is not None
        and decision in (AdmitDecision.NOT_YOUR_TURN, AdmitDecision.QUEUED)
        and await _fight_waits_on(deps, campaign_id, participant)
    ):
        decision = AdmitDecision.ADMITTED
    if decision == AdmitDecision.NOT_YOUR_TURN:
        # Valid intent, but another participant holds the turn (round-robin, OQ-7) — tell the
        # client to hold; it is NOT rejected, so a client may retry when the token rotates.
        await hub.publish(
            campaign_id,
            {"type": "not_your_turn", "participant_id": participant, "text": text, **echo},
        )
        return
    if decision == AdmitDecision.QUEUED:
        # A proposal-window arbiter HELD this non-holder intent as a PROPOSAL (D-38, G-10): surface
        # it to the whole table — no beat, no rotation — so the party can debate it on the
        # lane and the holder can enact it on their turn. NOT a rejection (the client may see it
        # acted on next); NOT a silent not_your_turn (a proposal is a first-class, visible event).
        await hub.publish(
            campaign_id,
            {"type": "proposal_opened", "participant_id": participant, "text": text, **echo},
        )
        return
    if decision != AdmitDecision.ADMITTED:  # REJECTED → no beat now
        await hub.publish(
            campaign_id,
            {"type": "intent_rejected", "participant_id": participant, "text": text, **echo},
        )
        return
    async with await _branch_lock(deps, hub, campaign_id):
        await _play_beat(
            deps, arbiter, hub, campaign_id, participant, text, action, echo, holds_turn, modifiers
        )


async def _play_beat(
    deps: ServerDeps,
    arbiter: TurnArbiter,
    hub: SessionHub,
    campaign_id: str,
    participant: str,
    text: str,
    action: dict[str, Any] | None,
    echo: dict[str, Any],
    holds_turn: bool,
    modifiers: dict[str, Any] | None = None,
) -> None:
    """An admitted intent's beat: run it and broadcast its frames. `holds_turn` says the sender
    held the table's turn (a fight turn played out of the table's order did not), so only then
    does the table's turn pass."""
    await hub.publish(
        campaign_id,
        {"type": "beat_started", "participant_id": participant, "intent": text, **echo},
    )
    chunks: list[str] = []
    result: BeatResult | None = None
    try:
        # an action rides only to a run_beat that takes one; a 3-argument run_beat (the declared
        # type, an embedder's) raises TypeError here, inside the try, as a failed beat (review)
        # (the same for modifiers, D-130: they ride only to a run_beat that takes them)
        if modifiers is not None:
            beat = deps.run_beat(campaign_id, participant, text, action, modifiers)  # type: ignore[call-arg]
        elif action is None:
            beat = deps.run_beat(campaign_id, participant, text)
        else:
            beat = deps.run_beat(campaign_id, participant, text, action)  # type: ignore[call-arg]
        async for chunk in beat:
            if isinstance(chunk, BeatResult):  # the committed beat (D-98), after the narration
                result = chunk
                continue
            if isinstance(chunk, BeatMechanics):  # what the rules decided, before it (D-100)
                await hub.publish(
                    campaign_id,
                    {
                        "type": "beat_checks",
                        "participant_id": participant,
                        "intent": text,
                        "mode": chunk.mode,
                        "checks": [c.model_dump(exclude_none=True) for c in chunk.outcomes],
                        **echo,
                    },
                )
                continue
            if chunk == NARRATION_DONE:  # D-71: the story is told; the player may type again
                await hub.publish(
                    campaign_id,
                    {
                        "type": "beat_narrated",
                        "participant_id": participant,
                        "intent": text,
                        **echo,
                    },
                )
                continue
            chunks.append(chunk)
            await hub.publish(
                campaign_id,
                {"type": "narration_chunk", "participant_id": participant, "text": chunk},
            )
    except ChoiceRefused as exc:
        # D-112: a fight waits on this player's choice (or the action can't be played): say why
        # and what they may do. Nothing was committed, and the turn stays theirs — no rotation.
        await hub.publish(
            campaign_id,
            {
                "type": "encounter_action_refused",
                "participant_id": participant,
                "reason": str(exc),
                "legal_actions": [a.model_dump() for a in exc.legal_actions],
                "waiting_on": exc.waiting_on,  # D-114: the character whose move it is, if another's
                **echo,
            },
        )
        # D-114, the one refusal that passes the table's turn: its holder is in a fight that
        # waits on someone else, so holding the turn for them would stall everyone not in it.
        if holds_turn and exc.waiting_on is not None:
            await arbiter.beat_committed(campaign_id, participant, "")
            await _pass_a_turn_that_cant_be_used(deps, arbiter, campaign_id)
        return
    except Exception as failure:
        # A beat failure (e.g. a ruleset mismatch, a provider error) must NOT crash the WS
        # connection — broadcast a graceful failure and keep the session alive (mirrors the CLI
        # play loop's "beat failed; nothing was saved"). Nothing was committed (pre-commit crash).
        # The raw exception is logged server-side, NOT fanned out to every client (holistic review:
        # str(exc) can carry internal detail — an info-disclosure across participants).
        logger.exception("beat failed for participant %s on campaign %s", participant, campaign_id)
        await hub.publish(
            campaign_id,
            {
                "type": "beat_failed",
                "participant_id": participant,
                "intent": text,
                "error": (
                    "your character changed while this turn was told; nothing was saved, send it "
                    "again"
                    if isinstance(failure, StaleStateError)
                    else _NO_CHARACTER
                    if isinstance(failure, UnboundParticipantError)
                    else "beat failed; nothing was saved"
                ),
                **echo,
            },
        )
        # A failed turn STILL yields the token (cross-phase review P7xP3): otherwise a
        # deterministically-failing holder (e.g. an unbound participant) would wedge the whole
        # party forever. The trade-off — a transient failure costs a turn — is acceptable; the
        # player gets the token back next round. (Only the holder's: a failed fight turn played
        # out of the table's order never held it, D-114 review.)
        if holds_turn:
            await arbiter.beat_committed(campaign_id, participant, "")
            await _pass_a_turn_that_cant_be_used(deps, arbiter, campaign_id)
        return
    commit_id = deps.last_commit(campaign_id) if deps.last_commit is not None else None
    deps.announced.add(commit_id, campaign_id)  # (engine_deps already did, at append time)
    await hub.publish(
        campaign_id,
        {
            "type": "beat_committed",
            "participant_id": participant,
            "intent": text,
            "narration": "".join(chunks).strip(),
            "commit_id": commit_id,  # matches the `commit` a client may get for it (D-67)
            **(_beat_details(result) if result is not None else {}),
            **echo,
        },
    )
    # The beat committed — let the arbiter rotate the turn token to the next participant (OQ-7).
    # A fight turn played out of the table's order (D-114) leaves the token where it was.
    if holds_turn:
        await arbiter.beat_committed(campaign_id, participant, "")
    await _pass_a_turn_that_cant_be_used(deps, arbiter, campaign_id)
