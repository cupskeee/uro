"""Build providers/routers from model-connection registry rows + model discovery (D-47).

Lives in the adapter layer (`uro_core.providers`, NOT the core ring): it constructs concrete
provider adapters and talks to Postgres/HTTP, so — like `uro_core.adapters` — the import-linter
forbids `domain/timeline/engines/pipeline/memory` from importing it. Shared by the CLI wiring
(`serve` router resolution) and the server (`refresh`/`test`/`reload` endpoints), so it must not
live in `uro_cli`.
"""

from __future__ import annotations

import asyncio
import logging
import os
import re
from typing import Any

import asyncpg
import httpx

from uro_core.errors import ProviderError
from uro_core.metering import describe_failure
from uro_core.ports.model_registry import ROLES, ModelConnection, ModelRegistry, RoleBinding
from uro_core.providers import codex_auth
from uro_core.providers.adapters.anthropic import AnthropicProvider
from uro_core.providers.adapters.cli import ClaudeCliProvider, CodexCliProvider
from uro_core.providers.adapters.codex import CodexResponsesProvider
from uro_core.providers.adapters.openai_compat import OpenAICompatProvider
from uro_core.providers.adapters.stub import StubProvider
from uro_core.providers.base import LLMProvider
from uro_core.providers.router import ProviderRouter

logger = logging.getLogger(__name__)

# Provider kinds that expose an embeddings endpoint. anthropic + codex serve only chat, so an
# `embedder` role resolving to one means semantic memory is OFF (embeddings raise every beat).
_EMBED_CAPABLE = frozenset({"openai", "local", "openai_compat", "stub"})


def _warn_if_embedder_cannot_embed(role_kind: dict[str, str]) -> None:
    """Announce whether semantic memory is on. The `embedder` role needs an embedding-capable
    provider; if it (directly, or via the `default` fallback) resolves to a chat-only kind, embeds
    fail silently every beat and long-range recall is dead — so warn LOUDLY at build (serve start /
    reload) rather than degrade quietly (review: the codex-embedder silent-off case)."""
    kind = role_kind.get("embedder") or role_kind.get("default")
    if kind is None:
        return  # nothing resolves the embedder yet (no default, no binding) — not our warning here
    if kind in _EMBED_CAPABLE:
        logger.info("semantic memory enabled (embedder → %s)", kind)
    else:
        logger.warning(
            "semantic memory is OFF: the 'embedder' role resolves to a %r provider, which has no "
            "embedding endpoint — long-range recall will silently do nothing. Bind embedder to an "
            "openai/local connection: `uro provider bind embedder <connection> <embedding-model>`.",
            kind,
        )


def check_reasoning_effort(conn: ModelConnection, effort: str | None) -> str | None:
    """Validate a binding's reasoning effort (D-71): a known level, on a connection kind whose
    adapter sends one. Returns the cleaned value (None/"" → None). Which levels a given MODEL
    accepts is the provider's call: `uro provider test --reasoning-effort` checks one."""
    from uro_core.ports.model_registry import EFFORT_KINDS, REASONING_EFFORTS

    effort = (effort or "").strip().lower() or None
    if effort is None:
        return None
    if effort not in REASONING_EFFORTS:
        raise ValueError(f"reasoning effort must be one of {', '.join(REASONING_EFFORTS)}")
    if conn.provider not in EFFORT_KINDS:
        raise ValueError(f"a {conn.provider!r} connection takes no reasoning effort")
    if conn.provider in ("claude_cli", "anthropic") and effort not in _CLAUDE_EFFORTS:
        # `claude --effort` and Anthropic's `output_config.effort` take only these; anything else
        # would fail every call (review)
        raise ValueError(f"a {conn.provider} effort must be one of {', '.join(_CLAUDE_EFFORTS)}")
    return effort


_CLAUDE_EFFORTS = ("low", "medium", "high", "xhigh", "max")
# The executable a CLI connection may run (D-72): base_url picks WHICH install, never what program.
_CLI_EXECUTABLES = {"claude_cli": "claude", "codex_cli": "codex"}


def check_cli_command(provider: str, base_url: str | None) -> None:
    """A `claude_cli`/`codex_cli` connection's base_url, if set, must be a path to that CLI (its
    file name `claude`/`codex`). It used to run any executable, so a connection was a way to run an
    arbitrary program with the server's environment (review). ValueError otherwise."""
    expected = _CLI_EXECUTABLES.get(provider)
    if expected is None or not base_url:
        return
    name = os.path.basename(base_url.rstrip("/\\"))
    if name not in (expected, f"{expected}.exe", f"{expected}.cmd"):
        raise ValueError(
            f"a {provider} connection's base_url must be the path to `{expected}`, not {name!r}"
        )


def provider_from_connection(
    conn: ModelConnection,
    model: str,
    access_token: str | None,
    *,
    reasoning_effort: str | None = None,
) -> LLMProvider:
    """Construct a provider from a registry connection row + its DECRYPTED credential (D-47). Pure
    — the caller resolves the secret (via the store's `get_secret`), so this is reusable for the
    router, the `test` probe, and `refresh` alike."""
    kind = conn.provider
    if kind == "stub":
        return StubProvider()
    if kind == "openai":
        return OpenAICompatProvider(
            reasoning_effort=reasoning_effort,
            model=model,
            api_key=access_token,
            base_url=conn.base_url or "https://api.openai.com/v1",
        )
    if kind == "local":
        return OpenAICompatProvider(
            reasoning_effort=reasoning_effort,
            model=model,
            api_key=access_token,
            base_url=conn.base_url
            or os.environ.get("URO_LOCAL_BASE_URL", "http://localhost:11434/v1"),
        )
    if kind == "openai_compat":
        if not conn.base_url:
            raise ValueError(f"connection {conn.name!r} (openai_compat) requires a base_url")
        return OpenAICompatProvider(
            model=model,
            api_key=access_token,
            base_url=conn.base_url,
            reasoning_effort=reasoning_effort,
        )
    if kind == "anthropic":
        return AnthropicProvider(
            model=model,
            api_key=access_token or "",
            base_url=conn.base_url or "https://api.anthropic.com",
            reasoning_effort=reasoning_effort,
        )
    if kind in ("claude_cli", "codex_cli"):
        # A locally installed, logged-in CLI run headlessly (D-72): the CLI's own login is the
        # credential, and `base_url` (if set) names its executable instead of an endpoint.
        check_cli_command(kind, conn.base_url)
        cli = ClaudeCliProvider if kind == "claude_cli" else CodexCliProvider
        return cli(model=model, command=conn.base_url, reasoning_effort=reasoning_effort)
    if kind == "codex":
        # The PURE path (one-shot probe): a static token, NO auto-refresh. The router path uses
        # `build_codex_provider` (a refresh-capable CodexTokenSource) instead. An expired token here
        # just 401s → the probe reports "reconnect", which is the right signal.
        async def _static_token(force_refresh: bool = False) -> str:
            if access_token is None:
                raise ProviderError(f"codex connection {conn.name!r} has no credential — reconnect")
            return access_token

        return CodexResponsesProvider(
            model=model,
            token_provider=_static_token,
            reasoning_effort=reasoning_effort,
            base_url=conn.base_url or codex_auth.CODEX_BASE_URL,
        )
    raise ValueError(f"connection {conn.name!r} has unknown provider kind {kind!r}")


class CodexTokenSource:
    """A refresh-capable token callable for the ROUTER path: reads the connection's stored codex
    tokens and, on expiry (or a forced 401-retry), refreshes via the OAuth endpoint and PERSISTS the
    rotation. `build_router_from_registry` SHARES one instance across every role bound to the same
    credential (cached by `auth_id`), so its `asyncio.Lock` actually serializes concurrent beats —
    two roles on one ChatGPT subscription can't race a refresh of the same grant (review)."""

    def __init__(self, store: ModelRegistry, auth_id: str | None) -> None:
        self._store = store
        self._auth_id = auth_id
        self._lock = asyncio.Lock()

    async def __call__(self, force_refresh: bool = False) -> str:
        if self._auth_id is None:
            raise ProviderError("codex connection has no linked credential — reconnect")
        async with self._lock:
            secret = await self._store.get_secret(self._auth_id)
            access = secret[0] if secret is not None else None
            refresh = secret[1] if secret is not None else None
            if access is None:
                raise ProviderError("codex credential is missing its token — reconnect")
            if force_refresh or codex_auth.token_is_expiring(access):
                if refresh is None:
                    raise ProviderError("codex token expired and no refresh token — reconnect")
                data = await codex_auth.refresh_access_token(refresh)
                access = str(data["access_token"])
                await self._store.update_credential_tokens(
                    self._auth_id,
                    access_token=access,
                    refresh_token=str(data.get("refresh_token") or refresh),
                )
            return access


def build_codex_provider(
    store: ModelRegistry,
    conn: ModelConnection,
    model: str,
    *,
    source: CodexTokenSource | None = None,
    reasoning_effort: str | None = None,
) -> CodexResponsesProvider:
    """Router-path codex provider. Pass a SHARED `source` so all roles on one credential reuse a
    single token source + lock (review); omitted → a fresh (unshared) one for a lone binding."""
    return CodexResponsesProvider(
        model=model,
        token_provider=source or CodexTokenSource(store, conn.auth_id),
        base_url=conn.base_url or codex_auth.CODEX_BASE_URL,
        reasoning_effort=reasoning_effort,
    )


async def _access_token(store: ModelRegistry, conn: ModelConnection) -> str | None:
    if conn.auth_id is None:
        return None
    secret = await store.get_secret(conn.auth_id)
    return secret[0] if secret is not None else None


async def build_router_from_registry(store: ModelRegistry) -> ProviderRouter | None:
    """Build a `ProviderRouter` from the DB-backed model-connection registry (D-47, docs/20).

    Returns None when the registry has no usable bindings (empty, or its tables are not migrated
    yet) so the caller falls back to the `uro.toml`/`--provider` seed. The reserved `default` role
    becomes the router default; a binding to a missing/disabled connection is skipped (that role
    then falls back to `default`). A CONFIGURED binding whose provider can't be built (bad KEK,
    missing credential) raises — the operator asked for it, so failing loudly beats silently
    serving the stub.
    """
    try:
        role_bindings = await store.list_role_bindings()
    except asyncpg.UndefinedTableError:
        return None  # registry tables absent (pre-D47 / unmigrated DB) → use the seed
    if not role_bindings:
        return None
    connections = {c.id: c for c in await store.list_connections()}
    bindings: dict[str, LLMProvider] = {}
    default: LLMProvider | None = None
    role_kind: dict[str, str] = {}  # role → its connection's provider kind (for the embedder guard)
    # One CodexTokenSource per credential, SHARED across every role bound to it (review): the lock
    # only serializes refreshes if the roles hold the SAME instance.
    codex_sources: dict[str, CodexTokenSource] = {}
    for rb in role_bindings:
        conn = connections.get(rb.connection_id)
        if conn is None or not conn.is_enabled:
            logger.warning(
                "role %r → connection %r missing/disabled; falling back to default",
                rb.role,
                rb.connection_id,
            )
            continue
        provider: LLMProvider
        if conn.provider == "codex":
            key = conn.auth_id or conn.id
            source = codex_sources.setdefault(key, CodexTokenSource(store, conn.auth_id))
            provider = build_codex_provider(
                store, conn, rb.model, source=source, reasoning_effort=rb.reasoning_effort
            )
        else:
            provider = provider_from_connection(
                conn,
                rb.model,
                await _access_token(store, conn),
                reasoning_effort=rb.reasoning_effort,
            )
        role_kind[rb.role] = conn.provider
        if rb.role == "default":
            default = provider
        else:
            bindings[rb.role] = provider
    _warn_if_embedder_cannot_embed(role_kind)
    if default is None:
        if not bindings:
            return None  # truly empty (or all bindings skipped) → seed fallback
        # Bindings but no `default`: any UNBOUND engine role would hit ProviderRouter._provider_for
        # → KeyError → the beat crashes mid-run (extractor/planner). Fail LOUD at build time (serve
        # startup / reload) with an actionable message rather than a latent per-beat crash
        # (holistic-review HIGH). If every role is bound, no default is needed and this is fine.
        unbound = sorted((ROLES - {"default"}) - set(bindings))
        if unbound:
            raise ValueError(
                f"model-connection registry binds {sorted(bindings)} but no 'default' role, and "
                f"roles {unbound} are unbound — they would crash mid-beat. Bind the default role: "
                "`uro provider bind default <connection> <model>`."
            )
    return ProviderRouter(bindings=bindings, default=default)


# ---- Model discovery + modality classification (slice 3) ------------------------


# The `embedder` role needs an EMBEDDING model; other roles a chat model. There is no universal
# cross-provider "is_embedding" flag, so classify per adapter by the model id. Unknown providers →
# "unknown" (the binding is allowed with a warning; a live `test` is the definitive check).
# On an endpoint whose models the owner names, a "chat" here is a guess: see `check_embedder`.
def classify_modality(provider: str, model_id: str) -> str:
    m = model_id.lower()
    if provider in ("anthropic", "codex", "claude_cli", "codex_cli"):
        return "chat"  # no embedding models: Anthropic, the codex backend, the CLIs (D-72)
    if provider in ("openai", "openai_compat", "local", "stub"):
        return "embedding" if "embed" in m else "chat"
    return "unknown"


async def discover_models(
    conn: ModelConnection,
    access_token: str | None,
    *,
    transport: httpx.AsyncBaseTransport | None = None,
) -> list[dict[str, str]]:
    """List a connection's available models as `[{id, modality}]` (best-effort). `stub` returns a
    canned pair; the real kinds hit the provider's model-list endpoint (OpenAI-compatible `/models`,
    Anthropic `/v1/models`). A network/HTTP failure raises (the caller maps it to a clean error).
    `transport` is a test seam."""
    if conn.provider == "stub":
        return [
            {"id": "stub-chat", "modality": "chat"},
            {"id": "stub-embed", "modality": "embedding"},
        ]
    if conn.provider == "claude_cli":  # Claude Code's model aliases (any full model id works too)
        return [{"id": m, "modality": "chat"} for m in ("haiku", "opus", "sonnet")]
    if (
        conn.provider == "codex_cli"
    ):  # `default` = Codex's built-in default (user config isn't read)
        return [{"id": "default", "modality": "chat"}]
    if conn.provider == "codex":
        return await codex_auth.discover_codex_models(
            access_token or "",
            base_url=conn.base_url or codex_auth.CODEX_BASE_URL,
            transport=transport,
        )
    headers: dict[str, str] = {}
    if conn.provider == "anthropic":
        base = (conn.base_url or "https://api.anthropic.com").rstrip("/")
        url = f"{base}/v1/models"
        if access_token:
            headers["x-api-key"] = access_token
            headers["anthropic-version"] = "2023-06-01"
    else:  # openai | openai_compat | local — the OpenAI-compatible /models endpoint
        base = (conn.base_url or "https://api.openai.com/v1").rstrip("/")
        url = f"{base}/models"
        if access_token:
            headers["Authorization"] = f"Bearer {access_token}"
    async with httpx.AsyncClient(timeout=30.0, transport=transport) as client:
        resp = await client.get(url, headers=headers)
        resp.raise_for_status()
        data = resp.json().get("data", [])
    ids = sorted({d["id"] for d in data if isinstance(d, dict) and isinstance(d.get("id"), str)})
    return [{"id": i, "modality": classify_modality(conn.provider, i)} for i in ids]


# The `test`-probe output ceiling. Small enough to be ~free on a chat model (it stops after a
# one-word reply anyway) but large enough that a reasoning model — an o-series model, or a Claude
# model whose adaptive thinking is on by default (D-110) — which spends the budget on hidden
# reasoning BEFORE any output, still gets to answer rather than failing the very probe this is
# meant to make pass.
_PROBE_MAX_TOKENS = 1024

# A known-good CHAT model to probe when `test` is called without one and the connection gives no
# better answer (see `default_probe_model`). Pinned names go stale as providers retire models, so
# they are the last resort, not the first.
_DEFAULT_PROBE_MODEL = {
    "openai": "gpt-4o-mini",
    "anthropic": "claude-haiku-4-5",
    "local": "llama3.1",
    "stub": "stub-chat",
    "codex": "gpt-5",  # fallback if a codex connection's models weren't discovered (review)
    "claude_cli": "haiku",
    "codex_cli": "default",
}


# Name parts of a provider's cheap chat tier, cheapest-sounding first (Uro Loom request 10).
_CHEAP_TIERS = ("haiku", "nano", "mini", "flash", "lite", "small")


def default_probe_model(conn: ModelConnection, bindings: list[RoleBinding] | None = None) -> str:
    """Pick the model a connection-level probe calls when the caller names none (D-110): a test
    should say whether the connection works with the models it will be USED with.

    1. The model bound to the `default` role, if that binding is on this connection; else the
       model of any other chat role bound to it (narrator first, then by role name); else the
       embedder's, on a connection used for nothing else (D-165).
    2. The pinned known-good chat default, if the connection lists it — by its exact id or as a
       dated id of it (`claude-haiku-4-5` ↔ `claude-haiku-4-5-20251001`, the form Anthropic
       lists), calling the id the connection lists — or if none were discovered.
    3. A discovered chat model of a CHEAP tier (`haiku`, `nano`, `mini`, `flash`, `lite`,
       `small`, in that order), else the first discovered chat model (Uro Loom request 10): a
       liveness check should cost next to nothing, and providers list newest or most capable
       first (Anthropic's leads with Fable). Not on `openai`, whose discovered list mixes in
       models the chat probe can't call that `classify_modality` can't tell apart (it leads,
       sorted, with the legacy base-completion `babbage-002`: the reported bug).
    4. The pinned default.
    """
    mine = [b for b in bindings or [] if b.connection_id == conn.id and b.model]
    order = {"default": 0, "narrator": 1}
    for b in sorted(mine, key=lambda b: (order.get(b.role, 2), b.role)):
        if b.role != "embedder" and classify_modality(conn.provider, b.model) == "chat":
            return b.model
    for b in mine:
        if b.role == "embedder":
            return b.model
    pinned = _DEFAULT_PROBE_MODEL.get(conn.provider, "")
    cached = [str(m["id"]) for m in conn.cached_models or [] if m.get("id")]
    if pinned and not cached:
        return pinned
    if pinned:
        for mid in cached:
            if mid == pinned or re.fullmatch(re.escape(pinned) + r"-\d{8}", mid):
                return mid
    if conn.provider != "openai":
        chat = [m for m in cached if classify_modality(conn.provider, m) == "chat"]
        for tier in _CHEAP_TIERS:
            for mid in chat:
                if re.search(rf"(^|[-_/.:]){tier}($|[-_/.:\d])", mid.lower()):
                    return mid
        if chat:
            return chat[0]
    return pinned


async def refresh_connection_models(
    store: ModelRegistry, connection_id: str
) -> list[dict[str, str]]:
    """Discover a connection's models (a LIVE provider call) and cache them with their modality
    (D-47 slice 3) — `POST /providers/{id}/refresh` and `uro provider refresh`. KeyError if the
    connection doesn't exist; a provider/network failure raises."""
    conn = await store.get_connection(connection_id)
    if conn is None:
        raise KeyError(connection_id)
    models = await discover_models(conn, await _access_token(store, conn))
    embedders = await _embedders_on(store, connection_id)
    models = [{**m, "modality": "embedding"} if m["id"] in embedders else m for m in models]
    await store.set_connection_models(connection_id, models)
    return models


async def _embedders_on(store: ModelRegistry, connection_id: str) -> set[str]:
    """The model bound to `embedder` on this connection, if any: whatever its name says, it is one
    (`check_embedder` let it be bound)."""
    return {
        b.model
        for b in await store.list_role_bindings()
        if b.role == "embedder" and b.connection_id == connection_id
    }


# Endpoints whose model names are the owner's to choose (a file name, a server's alias).
_OWNER_NAMED = frozenset({"local", "openai_compat"})


async def check_embedder(store: ModelRegistry, conn: ModelConnection, model: str) -> None:
    """Raise ValueError unless `model` can back the `embedder` role (D-47, D-165). A name that says
    it embeds is believed. Where the owner names the models, one that doesn't say so is asked for
    one embedding (a LIVE call): `gte-modernbert-base` and `bge-m3` are embedding models too."""
    if classify_modality(conn.provider, model) != "chat":
        return
    if conn.provider not in _OWNER_NAMED:
        raise ValueError(
            f"the embedder role needs an embedding model, not {model!r} "
            f"(a chat model on provider {conn.provider!r})"
        )
    out = await probe_connection(store, conn.id, model, embedding=True)
    if not out["ok"]:
        raise ValueError(
            f"the embedder role needs a model that gives embeddings; asked for one, {out['detail']}"
        )


# Kinds whose ProviderError text is safe to show (built without any credential in it). Every other
# kind shows only `ProviderError.detail`, which its adapter builds safe (D-110).
_DIAGNOSABLE = frozenset({"codex", "claude_cli", "codex_cli"})


async def probe_connection(
    store: ModelRegistry,
    connection_id: str,
    model: str = "",
    *,
    reasoning_effort: str | None = None,
    embedding: bool = False,
) -> dict[str, Any]:
    """A 1-call liveness probe of a connection (D-47 slice 3) — `POST /providers/{id}/test` and
    `uro provider test`. Returns `{ok, model, detail}` — `model` is the one actually probed
    (`default_probe_model` when the caller names none, D-110): a provider failure is `ok: False`
    with the safe reason in `detail`, not an error.
    KeyError if the connection doesn't exist; ValueError for an effort the connection can't take.
    With `reasoning_effort` (D-71) the probe sends it, so a model that rejects it fails here rather
    than on every call of the role it's bound to. Metered (stage `test`, D-66) when it can be.
    An embedding model is asked for an embedding: one whose name says so, one bound to `embedder`
    here, or any model with `embedding=True`."""
    from uro_core.providers.base import Message

    conn = await store.get_connection(connection_id)
    if conn is None:
        raise KeyError(connection_id)
    probe_model = model or default_probe_model(conn, await store.list_role_bindings())
    effort = check_reasoning_effort(conn, reasoning_effort)
    provider = provider_from_connection(
        conn, probe_model, await _access_token(store, conn), reasoning_effort=effort
    )
    router = ProviderRouter(
        bindings={"test": provider}, recorder=getattr(store, "record_llm_call", None)
    )
    embeds = (
        embedding
        or classify_modality(conn.provider, probe_model) == "embedding"
        or probe_model in await _embedders_on(store, connection_id)
    )
    try:
        if embeds:
            vectors = await router.embed("test", ["ping"])
            if not vectors or not vectors[0]:
                raise ProviderError("the provider returned no embedding")
        else:
            await router.complete(
                "test",
                [Message(role="user", content="ping")],
                # A ceiling, not a target (see _PROBE_MAX_TOKENS): ~free on a chat model, but
                # gives a reasoning model room past its hidden-reasoning spend.
                max_tokens=_PROBE_MAX_TOKENS,
            )
    except Exception as exc:
        # NEVER echo the raw provider/httpx exception text: it can carry the plaintext key (e.g.
        # "Illegal header value b'Bearer sk-…'") — report only the exception TYPE (review). The
        # exceptions are codex, whose adapter builds its ProviderError token-free (status + the
        # backend's error body), and the CLI kinds, whose errors are redacted (D-72) — so a
        # rejected call, or a CLI that isn't installed or logged in, is diagnosable.
        logger.warning("provider test failed for %s: %s", conn.provider, type(exc).__name__)
        failed = f"{conn.provider}:{probe_model} failed"
        if conn.provider in _DIAGNOSABLE and isinstance(exc, ProviderError):
            return {"ok": False, "model": probe_model, "detail": f"{failed} — {exc}"}
        # The same safe chain a failed call records (`describe_failure`): exception types, an HTTP
        # status, the adapter's safe detail — so a dropped connection reads `ConnectError`, not a
        # bare `ProviderError` (D-110, found live).
        return {"ok": False, "model": probe_model, "detail": f"{failed}: {describe_failure(exc)}"}
    return {"ok": True, "model": probe_model, "detail": f"{conn.provider}:{probe_model} responded"}
