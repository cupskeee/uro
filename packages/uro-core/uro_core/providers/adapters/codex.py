"""Codex (ChatGPT-subscription) inference adapter — the OpenAI **Responses API** (D-47).

Consumes the OAuth tokens minted by `providers/codex_auth.py` and speaks the Responses API at the
ChatGPT backend (`.../codex/responses`), NOT Chat Completions. It translates uro's
Chat-Completions-shaped `CompletionRequest` (a message list) into Responses' `instructions` +
`input`-item shape, and parses the Responses SSE event stream back to text.

Store-agnostic: it takes a `token_provider(force_refresh) -> access_token` async callable, so the
same adapter serves both the pure one-shot probe (a static token) and the router (a refresh-capable
token source). A 401 triggers one forced-refresh retry.

Restricted-backend note: the codex `/responses` endpoint is a SUBSET of the standard Responses API
— it 400s on parameters the real API accepts (e.g. `max_output_tokens`, confirmed live). The body
therefore carries only model/instructions/input/stream/store: NO temperature, NO output cap, and NO
`response_format` for json_mode (structured output rides the prompt). Embeddings are unsupported.
"""

from __future__ import annotations

import json
from collections.abc import AsyncIterator, Awaitable, Callable

import httpx

from uro_core.errors import ProviderError
from uro_core.providers.base import CompletionRequest, report_usage
from uro_core.providers.codex_auth import CODEX_BASE_URL, CodexAuthError, codex_inference_headers
from uro_core.providers.http_errors import retry_advice

# force_refresh -> a valid access token (refreshed+persisted by the caller if it wired that in).
TokenProvider = Callable[[bool], Awaitable[str]]


class CodexResponsesProvider:
    def __init__(
        self,
        *,
        model: str,
        token_provider: TokenProvider,
        base_url: str = CODEX_BASE_URL,
        timeout: float = 120.0,
        transport: httpx.AsyncBaseTransport | None = None,
        reasoning_effort: str | None = None,
    ) -> None:
        self._model = model
        self._reasoning_effort = reasoning_effort  # D-71; None = the backend's default
        self._token_provider = token_provider
        self._base_url = base_url.rstrip("/")
        self._timeout = timeout
        self._transport = transport  # test seam; None = real network transport

    @property
    def model(self) -> str:
        """The model id this adapter calls — read by `ProviderRouter.model_for` for metering."""
        return self._model

    def _body(self, req: CompletionRequest) -> dict[str, object]:
        # System messages become the Responses `instructions`; user/assistant turns become typed
        # input items (`input_text` vs `output_text`).
        instructions = "\n\n".join(m.content for m in req.messages if m.role == "system")
        input_items: list[dict[str, object]] = []
        for m in req.messages:
            if m.role == "system":
                continue
            kind = "output_text" if m.role == "assistant" else "input_text"
            input_items.append({"role": m.role, "content": [{"type": kind, "text": m.content}]})
        # The codex backend is a RESTRICTED subset of the Responses API — it 400s on parameters the
        # standard API accepts (`{"detail":"Unsupported parameter: max_output_tokens"}`, live). So
        # send ONLY the fields the working reference does: model + instructions + input + stream +
        # store. `max_tokens` is dropped (no output cap — matches the reference), `temperature` was
        # never added, and json_mode sends no `response_format`/`text.format` either; structured
        # output for the planner/extractor rides the PROMPT instruction + the parse-salvage path.
        body: dict[str, object] = {
            "model": self._model,
            "input": input_items,
            "stream": True,
            "store": False,  # no server-side conversation persistence
        }
        if instructions:
            body["instructions"] = instructions
        if self._reasoning_effort:  # the backend accepts this one (D-71, verified live)
            body["reasoning"] = {"effort": self._reasoning_effort}
        return body

    async def stream(self, req: CompletionRequest) -> AsyncIterator[str]:
        body = self._body(req)
        url = f"{self._base_url}/responses"
        # Attempt 0: current token. Attempt 1: force a refresh (the 401-retry path). A 401 on the
        # FINAL attempt reaches raise_for_status → the HTTPStatusError handler renders it as a clean
        # "reconnect" (the token is dead, not merely stale) rather than a raw httpx message.
        for attempt in range(2):
            # Obtaining the token can itself fail (a dead/rate-limited refresh) — surface it as a
            # ProviderError like every other adapter, so the pipeline's `except ProviderError`
            # graceful-degradation path catches it instead of a raw CodexAuthError crashing the beat
            # (review). The CodexAuthError messages are status-code based and carry no token.
            try:
                token = await self._token_provider(attempt == 1)
            except CodexAuthError as exc:
                raise ProviderError(f"codex auth failed: {exc}") from exc
            headers = codex_inference_headers(token)
            try:
                async with (
                    httpx.AsyncClient(timeout=self._timeout, transport=self._transport) as client,
                    client.stream("POST", url, headers=headers, json=body) as resp,
                ):
                    if resp.status_code == 401 and attempt == 0:
                        continue  # token likely stale → refresh and retry once
                    if resp.status_code >= 400:
                        # The RESPONSE body is the backend's own error JSON — safe to surface (it
                        # carries no token; the token is only in the request header), and it's the
                        # only way to diagnose a rejected request shape / model / missing header.
                        detail = (await resp.aread()).decode("utf-8", "replace").strip()[:500]
                        # chained, so metering records the status (`… ← HTTPStatusError (HTTP
                        # 429)`), as it does for the adapters that raise_for_status (review)
                        status = httpx.HTTPStatusError(
                            f"HTTP {resp.status_code}", request=resp.request, response=resp
                        )
                        if resp.status_code == 401:
                            raise ProviderError(
                                "codex request failed: 401 Unauthorized after refresh — reconnect"
                            ) from status
                        raise ProviderError(
                            f"codex request failed: HTTP {resp.status_code} — {detail}",
                            **retry_advice(status),
                        ) from status
                    async for piece in self._parse_sse(resp):
                        yield piece
                    return
            except httpx.HTTPError as exc:
                # Report only the exception TYPE, never the raw text: a malformed-header error
                # (httpx.LocalProtocolError ⊂ HTTPError) can embed the `Authorization: Bearer <tok>`
                # value → a token leak (review; mirrors the D-47 refresh/test hardening).
                raise ProviderError(
                    f"codex request failed: {type(exc).__name__}", **retry_advice(exc)
                ) from exc

    async def complete(self, req: CompletionRequest) -> str:
        # The Responses path always streams; the extractor/planner just want the whole text.
        return "".join([piece async for piece in self.stream(req)])

    async def embed(self, texts: list[str]) -> list[list[float]]:
        raise ProviderError(
            "the codex (ChatGPT-subscription) provider has no embedding endpoint; bind the "
            "embedder role to an API-key provider (openai/local)",
            unsupported=True,
        )

    async def _parse_sse(self, resp: httpx.Response) -> AsyncIterator[str]:
        async for line in resp.aiter_lines():
            if not line.startswith("data:"):
                continue
            data = line[len("data:") :].strip()
            if not data or data == "[DONE]":
                continue
            try:
                evt = json.loads(data)
            except json.JSONDecodeError:
                continue
            etype = evt.get("type")
            if etype == "response.output_text.delta":
                piece = evt.get("delta")
                if piece:
                    yield piece
            elif etype == "response.completed":  # carries the call's token usage (D-66)
                usage = (evt.get("response") or {}).get("usage") or {}
                report_usage(
                    tokens_in=usage.get("input_tokens"), tokens_out=usage.get("output_tokens")
                )
            elif etype in ("response.failed", "error"):
                err = evt.get("error") or (evt.get("response") or {}).get("error") or {}
                msg = err.get("message") if isinstance(err, dict) else str(err)
                raise ProviderError(f"codex responded with an error: {msg}")
