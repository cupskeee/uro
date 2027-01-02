"""D-47 (docs/20): the instance-level, DB-backed model-connection registry — connections, encrypted
credentials, and role bindings, plus resolving them into a ProviderRouter. Deterministic (no live
model — the `stub` provider kind exercises the wiring). The credential/router tests need a KEK; the
CRUD/FK tests are DB-only. Registry rows are OFF THE BRANCH/EVENT AXIS (an operational table).
"""

import json

import httpx
import pytest
from cryptography.fernet import Fernet
from uro_core.adapters.crypto import SecretsUnavailable, decrypt_secret, encrypt_secret
from uro_core.adapters.postgres.store import PostgresEventStore

# --- crypto (unit, no DB) --------------------------------------------------------


def test_crypto_round_trip(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("URO_SECRET_KEY", Fernet.generate_key().decode())
    ciphertext = encrypt_secret("sk-super-secret")
    assert ciphertext != "sk-super-secret"  # actually encrypted, not stored plaintext
    assert decrypt_secret(ciphertext) == "sk-super-secret"


def test_crypto_fails_closed_without_a_key(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("URO_SECRET_KEY", raising=False)
    with pytest.raises(SecretsUnavailable):
        encrypt_secret("sk-x")  # refuse to persist plaintext when no KEK is configured


def test_crypto_rejects_wrong_key(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("URO_SECRET_KEY", Fernet.generate_key().decode())
    ciphertext = encrypt_secret("sk-x")
    monkeypatch.setenv("URO_SECRET_KEY", Fernet.generate_key().decode())  # rotate → can't decrypt
    with pytest.raises(SecretsUnavailable):
        decrypt_secret(ciphertext)


# --- registry CRUD + FK behavior (DB) --------------------------------------------
#
# The `store` fixture does NOT roll back, so these tests clean up their own rows — leftover
# role_bindings would otherwise be picked up by a later `uro serve` and hijack its provider router.


async def test_connection_and_binding_crud(store: PostgresEventStore) -> None:
    cid = await store.add_connection(name="local ollama", provider="local")
    try:
        conns = await store.list_connections()
        assert any(c.id == cid and c.name == "local ollama" and c.is_enabled for c in conns)
        assert (await store.get_connection(cid)).provider == "local"  # type: ignore[union-attr]

        await store.set_role_binding("default", cid, "llama3.1")
        await store.set_role_binding("narrator", cid, "llama3.1")
        roles = {b.role: b for b in await store.list_role_bindings()}
        assert roles["default"].connection_id == cid and roles["narrator"].model == "llama3.1"

        # bind is an upsert (one row per role).
        await store.set_role_binding("narrator", cid, "qwen2.5")
        roles = {b.role: b for b in await store.list_role_bindings()}
        assert roles["narrator"].model == "qwen2.5"

        assert await store.delete_role_binding("narrator") is True
        assert "narrator" not in {b.role for b in await store.list_role_bindings()}
        assert await store.delete_role_binding("narrator") is False  # already gone → no-op
    finally:
        await store.delete_connection(cid)  # cascades the `default` binding


async def test_credentials_are_encrypted_at_rest(
    store: PostgresEventStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("URO_SECRET_KEY", Fernet.generate_key().decode())
    cred_id = await store.add_credential(provider="openai", access_token="sk-plaintext-123")
    try:
        # The raw column holds CIPHERTEXT, never the plaintext.
        async with store.pool.acquire() as conn:
            raw = await conn.fetchval(
                "SELECT access_token FROM provider_credentials WHERE id = $1", cred_id
            )
        assert raw != "sk-plaintext-123"
        assert decrypt_secret(raw) == "sk-plaintext-123"

        # list_credentials exposes METADATA only — never the secret.
        creds = await store.list_credentials()
        meta = next(c for c in creds if c.id == cred_id)
        assert meta.provider == "openai" and meta.has_access_token is True
        assert "sk-plaintext-123" not in meta.model_dump_json()

        # get_secret decrypts for the wiring layer.
        secret = await store.get_secret(cred_id)
        assert secret == ("sk-plaintext-123", None)
        assert await store.get_secret("nope") is None
    finally:
        await store.delete_credential(cred_id)


async def test_delete_credential_sets_connection_auth_null(
    store: PostgresEventStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("URO_SECRET_KEY", Fernet.generate_key().decode())
    cred_id = await store.add_credential(provider="openai", access_token="sk-x")
    conn_id = await store.add_connection(name="oai", provider="openai", auth_id=cred_id)
    try:
        assert await store.delete_credential(cred_id) is True
        survivor = await store.get_connection(conn_id)
        assert survivor is not None and survivor.auth_id is None  # UNLINKED, not cascade-deleted
    finally:
        await store.delete_connection(conn_id)


async def test_delete_connection_cascades_its_bindings(store: PostgresEventStore) -> None:
    conn_id = await store.add_connection(name="stub", provider="stub")
    await store.set_role_binding("narrator", conn_id, "n/a")
    assert await store.delete_connection(conn_id) is True  # cascade removes the binding + cleans up
    assert "narrator" not in {b.role for b in await store.list_role_bindings()}


# --- slice 3: model discovery + modality + provider construction ------------------

from uro_core.ports.model_registry import ModelConnection  # noqa: E402
from uro_core.providers.adapters.anthropic import AnthropicProvider  # noqa: E402
from uro_core.providers.adapters.openai_compat import OpenAICompatProvider  # noqa: E402
from uro_core.providers.adapters.stub import StubProvider  # noqa: E402
from uro_core.providers.registry import (  # noqa: E402
    classify_modality,
    discover_models,
    provider_from_connection,
)


def test_classify_modality() -> None:
    assert classify_modality("openai", "text-embedding-3-small") == "embedding"
    assert classify_modality("openai", "gpt-4o") == "chat"
    assert classify_modality("local", "nomic-embed-text") == "embedding"
    assert classify_modality("anthropic", "claude-sonnet-5") == "chat"  # no embedding models
    assert classify_modality("mystery", "whatever") == "unknown"  # unclassifiable provider


async def test_discover_models_stub_is_canned() -> None:
    conn = ModelConnection(id="c", name="stub", provider="stub")
    models = await discover_models(conn, None)
    assert {m["id"]: m["modality"] for m in models} == {
        "stub-chat": "chat",
        "stub-embed": "embedding",
    }


def test_provider_from_connection_injects_creds_and_base_url() -> None:
    oai = provider_from_connection(
        ModelConnection(id="c1", name="o", provider="openai"), "gpt-4o", "sk-x"
    )
    assert isinstance(oai, OpenAICompatProvider) and oai._api_key == "sk-x"
    ant = provider_from_connection(
        ModelConnection(id="c2", name="a", provider="anthropic", base_url="https://p"),
        "claude-sonnet-5",
        "sk-y",
    )
    assert isinstance(ant, AnthropicProvider) and ant._base_url == "https://p"
    assert isinstance(
        provider_from_connection(ModelConnection(id="c3", name="s", provider="stub"), "m", None),
        StubProvider,
    )
    with pytest.raises(ValueError):  # openai_compat needs a base_url
        provider_from_connection(
            ModelConnection(id="c4", name="x", provider="openai_compat"), "m", None
        )


async def test_set_connection_models_persists_cached_models(store: PostgresEventStore) -> None:
    cid = await store.add_connection(name="oai", provider="openai")
    try:
        models = [
            {"id": "gpt-4o", "modality": "chat"},
            {"id": "text-embedding-3", "modality": "embedding"},
        ]
        assert await store.set_connection_models(cid, models) is True
        got = await store.get_connection(cid)
        assert got is not None and got.cached_models == models  # jsonb round-trips
        assert await store.set_connection_models("nope", models) is False
    finally:
        await store.delete_connection(cid)


# --- holistic-review hardening: secret sanitization + defaultless-router refusal -----------------

from uro_core.adapters.crypto import clean_secret  # noqa: E402


def test_clean_secret_strips_and_rejects_control_chars() -> None:
    # Surrounding whitespace/newlines (routine copy-paste) are stripped → stored clean, no leak.
    assert clean_secret("  sk-x  ") == "sk-x"
    assert clean_secret("sk-x\n") == "sk-x"
    assert clean_secret(None) is None
    # An EMBEDDED CR/LF (which strip can't remove) is refused — else httpx builds an "Illegal header
    # value b'Bearer sk-…'" whose text carries the plaintext key into the refresh/test surfaces.
    for bad in ("sk\ry", "sk\nmore", "a\rb"):
        with pytest.raises(ValueError):
            clean_secret(bad)


async def test_add_credential_rejects_an_embedded_newline_key(
    store: PostgresEventStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("URO_SECRET_KEY", Fernet.generate_key().decode())
    with pytest.raises(ValueError):
        await store.add_credential(provider="openai", access_token="sk-leak\nmore")


# --- per-role reasoning effort (D-71) ---------------------------------------------


async def test_a_binding_carries_its_reasoning_effort(store: PostgresEventStore) -> None:
    from uro_core.domain.ids import new_id

    cid = await store.add_connection(name=f"o-{new_id()}", provider="openai")
    try:
        await store.set_role_binding("extractor", cid, "gpt-5.6-luna", reasoning_effort="low")
        (bound,) = [b for b in await store.list_role_bindings() if b.role == "extractor"]
        assert bound.reasoning_effort == "low"
        await store.set_role_binding("extractor", cid, "gpt-5.6-luna")  # rebinding resets it
        (bound,) = [b for b in await store.list_role_bindings() if b.role == "extractor"]
        assert bound.reasoning_effort is None
    finally:
        await store.delete_role_binding("extractor")
        await store.delete_connection(cid)


def test_reasoning_effort_is_checked_and_sent() -> None:
    # D-71: measured on the replayed Ashfall session, the extractor at `low` ran ~40% faster and
    # kept the same key news. Only adapters that send an effort accept one, and only a known level.
    import json

    import httpx
    from uro_core.providers.adapters.codex import CodexResponsesProvider
    from uro_core.providers.base import CompletionRequest, Message
    from uro_core.providers.registry import check_reasoning_effort

    codex = ModelConnection(id="c", name="c", provider="codex")
    assert check_reasoning_effort(codex, " LOW ") == "low"
    assert check_reasoning_effort(codex, "") is None
    with pytest.raises(ValueError, match="one of"):
        check_reasoning_effort(codex, "turbo")
    with pytest.raises(ValueError, match="stub"):  # a kind whose adapter sends none
        check_reasoning_effort(ModelConnection(id="s", name="s", provider="stub"), "low")

    async def token(force: bool) -> str:
        return "t"

    req = CompletionRequest(messages=[Message(role="user", content="hi")], stage_tag="extractor")
    body = CodexResponsesProvider(model="m", token_provider=token, reasoning_effort="low")._body(
        req
    )
    assert body["reasoning"] == {"effort": "low"}
    assert "reasoning" not in CodexResponsesProvider(model="m", token_provider=token)._body(req)

    seen: list[dict] = []  # type: ignore[type-arg]

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(json.loads(request.content))
        return httpx.Response(200, json={"choices": [{"message": {"content": "{}"}}]})

    oai = provider_from_connection(
        ModelConnection(id="o", name="o", provider="openai"),
        "o4-mini",
        "sk",
        reasoning_effort="low",
    )
    assert isinstance(oai, OpenAICompatProvider)
    oai._transport = httpx.MockTransport(handler)
    import asyncio

    asyncio.run(oai.complete(req))
    assert seen[0]["reasoning_effort"] == "low"


def test_an_effort_drops_temperature_for_gpt5_on_openai() -> None:
    # D-71 review: OpenAI rejects `temperature` beside `reasoning_effort` on GPT-5-family models,
    # so a binding that sets an effort gets the reasoning-model dialect.
    from uro_core.providers.base import CompletionRequest, Message

    req = CompletionRequest(
        messages=[Message(role="user", content="hi")], stage_tag="extractor", max_tokens=99
    )
    tuned = OpenAICompatProvider(model="gpt-5.1", reasoning_effort="low")
    body: dict = {}  # type: ignore[type-arg]
    tuned._apply_sampling(body, req)
    assert body == {"max_completion_tokens": 99, "reasoning_effort": "low"}
    plain: dict = {}  # type: ignore[type-arg]
    OpenAICompatProvider(model="gpt-4o")._apply_sampling(plain, req)
    assert "temperature" in plain and "reasoning_effort" not in plain


async def test_a_connection_test_can_send_an_effort(
    store: PostgresEventStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    # D-71 review: `uro provider test` never sent an effort, so a model that rejects one passed the
    # test and then failed every call of the role it was bound to.
    from uro_core.domain.ids import new_id
    from uro_core.providers import registry as reg
    from uro_core.providers.registry import probe_connection

    seen: list[str | None] = []
    real = reg.provider_from_connection

    def spy(conn, model, token, *, reasoning_effort=None):  # type: ignore[no-untyped-def]
        seen.append(reasoning_effort)
        return real(ModelConnection(id="s", name="s", provider="stub"), model, None)

    monkeypatch.setattr(reg, "provider_from_connection", spy)
    oai = await store.add_connection(name=f"o-{new_id()}", provider="openai")
    stub = await store.add_connection(name=f"s-{new_id()}", provider="stub")
    try:
        assert (await probe_connection(store, oai, "gpt-5.1", reasoning_effort="low"))["ok"]
        assert seen == ["low"]
        with pytest.raises(ValueError, match="stub"):  # a kind that takes none says so
            await probe_connection(store, stub, "stub-chat", reasoning_effort="low")
    finally:
        await store.delete_connection(oai)
        await store.delete_connection(stub)


def test_a_probe_picks_a_model_the_connection_is_used_with() -> None:
    # D-110 (Uro Loom request 8): the bound model first, then the pinned default if the connection
    # has it, then a discovered chat model — the pinned name only as the last resort.
    from uro_core.ports.model_registry import RoleBinding
    from uro_core.providers.registry import default_probe_model

    ant = ModelConnection(
        id="a",
        name="a",
        provider="anthropic",
        cached_models=[{"id": "claude-opus-5-5"}, {"id": "claude-sonnet-5-5"}],
    )
    bound = [
        RoleBinding(role="extractor", connection_id="a", model="claude-haiku-5-5"),
        RoleBinding(role="default", connection_id="a", model="claude-sonnet-5-5"),
        RoleBinding(role="narrator", connection_id="other", model="gpt-5"),
    ]
    assert default_probe_model(ant, bound) == "claude-sonnet-5-5"  # default role wins
    assert default_probe_model(ant, bound[:1]) == "claude-haiku-5-5"  # else any bound chat role
    assert default_probe_model(ant, bound[2:]) == "claude-opus-5-5"  # another connection's: no
    assert default_probe_model(ant.model_copy(update={"cached_models": []})) == "claude-haiku-4-5"
    oai = ModelConnection(
        id="o",
        name="o",
        provider="openai",
        cached_models=[{"id": "babbage-002"}, {"id": "gpt-4o-mini"}, {"id": "text-embedding-3"}],
    )
    assert default_probe_model(oai) == "gpt-4o-mini"  # the pinned default it has, not babbage


def test_an_anthropic_connection_takes_an_effort() -> None:
    from uro_core.providers.registry import check_reasoning_effort

    ant = ModelConnection(id="a", name="a", provider="anthropic")
    assert check_reasoning_effort(ant, "low") == "low"
    with pytest.raises(ValueError, match="anthropic effort"):
        check_reasoning_effort(ant, "minimal")


async def test_a_failed_probe_says_why_and_which_model(
    store: PostgresEventStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    # D-110 (request 9): the status and the provider's own error reach the reply, never the key.
    import httpx
    from uro_core.domain.ids import new_id
    from uro_core.providers import registry as reg
    from uro_core.providers.adapters.anthropic import AnthropicProvider
    from uro_core.providers.registry import probe_connection

    body = {"error": {"type": "authentication_error", "message": "invalid x-api-key"}}

    def refusing(conn, model, token, *, reasoning_effort=None):  # type: ignore[no-untyped-def]
        return AnthropicProvider(
            model=model,
            api_key="sk-ant-0123456789",
            transport=httpx.MockTransport(lambda request: httpx.Response(401, json=body)),
        )

    monkeypatch.setattr(reg, "provider_from_connection", refusing)
    ant = await store.add_connection(name=f"a-{new_id()}", provider="anthropic")
    try:
        out = await probe_connection(store, ant, "claude-opus-5-5")
    finally:
        await store.delete_connection(ant)
    assert out["ok"] is False and out["model"] == "claude-opus-5-5"
    assert out["detail"] == (
        "anthropic:claude-opus-5-5 failed: ProviderError ← HTTPStatusError (HTTP 401) — "
        "HTTP 401 authentication_error: invalid x-api-key"
    )
    assert "sk-ant" not in out["detail"]


def test_an_unbound_probe_takes_a_cheap_model_not_the_list_head() -> None:
    # Uro Loom request 10: Anthropic lists Haiku 4.5 by its dated id and sorts Fable first, so an
    # unbound connection was probed on Claude Fable 5. The pinned default now matches its dated id,
    # and with nothing pinned listed a cheap tier beats list order.
    from uro_core.providers.registry import default_probe_model

    listed = ["claude-fable-5", "claude-haiku-4-5-20251001", "claude-opus-5-5", "claude-sonnet-5-5"]
    ant = ModelConnection(
        id="a", name="a", provider="anthropic", cached_models=[{"id": m} for m in listed]
    )
    assert default_probe_model(ant) == "claude-haiku-4-5-20251001"  # the id the connection lists
    no_45 = ant.model_copy(
        update={
            "cached_models": [{"id": m} for m in listed if "4-5" not in m]
            + [{"id": "claude-haiku-5-5"}]
        }
    )
    assert default_probe_model(no_45) == "claude-haiku-5-5"  # a cheap tier, not claude-fable-5
    compat = ModelConnection(
        id="c",
        name="c",
        provider="openai_compat",
        cached_models=[{"id": "big-model-70b"}, {"id": "qwen-mini"}, {"id": "geminist"}],
    )
    assert default_probe_model(compat) == "qwen-mini"


async def _embeds_only(request: httpx.Request) -> httpx.Response:
    """A local server with one embedding model under a name that doesn't say so, and a chat one."""
    model = json.loads(request.content)["model"] if request.content else ""
    if request.url.path.endswith("/models"):
        return httpx.Response(200, json={"data": [{"id": "bge-m3"}, {"id": "llama3"}]})
    if request.url.path.endswith("/embeddings") and model == "bge-m3":
        return httpx.Response(200, json={"data": [{"embedding": [0.1, 0.2]}]})
    if request.url.path.endswith("/embeddings") and model == "hollow":
        return httpx.Response(200, json={"data": []})
    return httpx.Response(501, json={"error": {"message": "not supported"}})


@pytest.mark.parametrize("kind", ["local", "openai_compat"])
async def test_a_model_the_owner_named_is_asked_whether_it_embeds(
    store: PostgresEventStore, monkeypatch: pytest.MonkeyPatch, kind: str
) -> None:
    # D-165: the rule by name ("embed" in it) refused bge-m3 and gte-modernbert-base.
    from uro_core.providers.registry import (
        check_embedder,
        probe_connection,
        refresh_connection_models,
    )

    real = httpx.AsyncClient
    monkeypatch.setattr(
        httpx,
        "AsyncClient",
        lambda **kw: real(**{**kw, "transport": httpx.MockTransport(_embeds_only)}),
    )
    before = await store.list_role_bindings()
    cid = await store.add_connection(name="mine", provider=kind, base_url="http://127.0.0.1:1/v1")
    conn = await store.get_connection(cid)
    assert conn is not None
    try:
        await check_embedder(store, conn, "bge-m3")
        for chat in ("llama3", "hollow"):
            with pytest.raises(ValueError, match="needs a model that gives embeddings"):
                await check_embedder(store, conn, chat)
        await store.set_role_binding("embedder", cid, "bge-m3")
        listed = {m["id"]: m["modality"] for m in await refresh_connection_models(store, cid)}
        assert listed == {"bge-m3": "embedding", "llama3": "chat"}
        out = await probe_connection(store, cid)  # "Test": with the model it is used with
        assert (out["ok"], out["model"]) == (True, "bge-m3")
    finally:
        await store.delete_connection(cid)
        for b in before:
            await store.set_role_binding(
                b.role, b.connection_id, b.model, reasoning_effort=b.reasoning_effort
            )


async def test_a_hosted_chat_model_is_refused_without_a_call(store: PostgresEventStore) -> None:
    from uro_core.providers.registry import check_embedder

    conn = ModelConnection(id="c", name="o", provider="openai")
    with pytest.raises(ValueError, match="a chat model on provider 'openai'"):
        await check_embedder(store, conn, "gpt-4o")
    await check_embedder(store, conn, "text-embedding-3-small")  # by its name, no call
