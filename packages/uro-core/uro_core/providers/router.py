"""Role-based provider router (docs/04).

Maps an engine role (narrator, dialogue, planner, …) to a bound provider. One
physical model may serve every role in Phase 0; the indirection costs nothing and
lets per-role optimization arrive later without touching the pipeline.
"""

from __future__ import annotations

import asyncio
import logging
import time
from collections.abc import AsyncIterator, Awaitable, Callable
from typing import Any, TypeVar

from uro_core.errors import ProviderError
from uro_core.metering import RESPONSE_CAP, LLMCall, describe_failure, prompt_hash
from uro_core.providers.base import CompletionRequest, LLMProvider, Message, Usage, collect_usage

logger = logging.getLogger(__name__)

T = TypeVar("T")

# Where a router records each call (D-66) — the Engine points it at its store's `record_llm_call`.
Recorder = Callable[[LLMCall], Awaitable[None]]


# The seconds before each further try of a call that failed for a passing reason (D-143): a rate
# limit, an overloaded or unreachable server. A provider that says how long to wait is believed, up
# to the longest a player should sit in front of.
RETRY_DELAYS = (1.0, 3.0)
_LONGEST_WAIT = 15.0


class ProviderRouter:
    def __init__(
        self,
        bindings: dict[str, LLMProvider],
        default: LLMProvider | None = None,
        *,
        recorder: Recorder | None = None,
        retry_delays: tuple[float, ...] = RETRY_DELAYS,
    ) -> None:
        self._bindings = bindings
        self._default = default
        # The router's own recorder meters calls made without one (D-66): the world-authoring stages
        # (backfill, probe). An Engine passes ITS store's recorder on every call, so two engines
        # sharing one router each meter into their own store (review).
        self.recorder = recorder
        self._retry_delays = retry_delays

    def _provider_for(self, role: str) -> LLMProvider:
        provider = self._bindings.get(role, self._default)
        if provider is None:
            raise KeyError(f"no provider bound for role {role!r} and no default set")
        return provider

    async def _again(self, role: str, attempt: int, exc: BaseException) -> bool:
        """Whether to try a failed call again, after waiting. `attempt` counts from 0."""
        if not isinstance(exc, ProviderError) or not exc.transient:
            return False
        if attempt >= len(self._retry_delays):
            return False
        wait = max(self._retry_delays[attempt], exc.retry_after or 0.0)
        if wait > _LONGEST_WAIT:
            return False
        logger.warning("%s call failed, trying again in %.0fs: %s", role, wait, exc)
        await asyncio.sleep(wait)
        return True

    async def _retried(self, role: str, call: Callable[[], Awaitable[T]]) -> T:
        attempt = 0
        while True:
            try:
                return await call()
            except ProviderError as exc:
                if not await self._again(role, attempt, exc):
                    raise
            attempt += 1

    def has_role(self, role: str) -> bool:
        """True if `role` is EXPLICITLY bound (not merely resolvable via the default). Used to make
        an optional role (e.g. `dialogue` speech-routing) opt-in: bound → on, unbound → off."""
        return role in self._bindings

    def same_binding(self, a: str, b: str) -> bool:
        """Whether two roles are served by the same provider object, or the same kind of provider
        with the same model (D-92: a probe needn't ask one model twice, and a judge grading its
        own model is self-judged)."""
        pa, pb = self._bindings.get(a, self._default), self._bindings.get(b, self._default)
        if pa is None or pb is None:
            return pa is pb
        if pa is pb:
            return True
        return (
            type(pa) is type(pb)
            and self.model_for(a) is not None
            and (self.model_for(a) == self.model_for(b))
        )

    def model_for(self, role: str) -> str | None:
        """The model id serving `role`, for metering — or None if nothing serves it or the provider
        doesn't expose a `model` (the port doesn't require one; the stub has none)."""
        model = getattr(self._bindings.get(role, self._default), "model", None)
        return model if isinstance(model, str) and model else None

    async def stream(
        self,
        role: str,
        messages: list[Message],
        *,
        temperature: float = 0.9,
        max_tokens: int | None = None,
        branch_id: str | None = None,
        recorder: Recorder | None = None,
    ) -> AsyncIterator[str]:
        provider = self._provider_for(role)
        req = CompletionRequest(
            messages=messages,
            stage_tag=role,
            temperature=temperature,
            max_tokens=max_tokens,
        )
        attempt = 0
        while True:
            told = False  # once a word is out it can't be taken back, so no second try
            started = time.perf_counter()
            error: str | None = None
            with collect_usage() as usage:
                try:
                    async for chunk in provider.stream(req):
                        told = True
                        yield chunk
                    return
                except (Exception, asyncio.CancelledError) as exc:  # (a consumer stopping isn't)
                    error = describe_failure(exc)
                    failure = exc
                finally:  # narration is the beat's own text: metered, not stored again here
                    await self._record(
                        role, messages, started, usage, None, branch_id, recorder, error
                    )
            if told or not await self._again(role, attempt, failure):
                raise failure
            attempt += 1

    async def complete(
        self,
        role: str,
        messages: list[Message],
        *,
        json_mode: bool = False,
        json_schema: dict[str, Any] | None = None,
        temperature: float = 0.2,
        max_tokens: int | None = None,
        branch_id: str | None = None,
        recorder: Recorder | None = None,
    ) -> str:
        provider = self._provider_for(role)
        req = CompletionRequest(
            messages=messages,
            stage_tag=role,
            temperature=temperature,
            max_tokens=max_tokens,
            json_mode=json_mode,
            json_schema=json_schema,
        )

        async def once() -> str:
            started = time.perf_counter()
            raw: str | None = None
            error: str | None = None
            with collect_usage() as usage:
                try:
                    raw = await provider.complete(req)
                    return raw
                except (Exception, asyncio.CancelledError) as exc:
                    # (an interrupted call isn't a success either) A failure keeps whatever the
                    # provider did return — a truncated extractor JSON is exactly the response worth
                    # reading afterwards (review)
                    raw = getattr(exc, "partial_response", None)
                    error = describe_failure(exc)
                    raise
                finally:  # a structured call: its full response is kept
                    await self._record(
                        role, messages, started, usage, raw, branch_id, recorder, error
                    )

        return await self._retried(role, once)

    async def embed(
        self,
        role: str,
        texts: list[str],
        *,
        branch_id: str | None = None,
        recorder: Recorder | None = None,
    ) -> list[list[float]]:
        provider = self._provider_for(role)

        async def once() -> list[list[float]]:
            started = time.perf_counter()
            error: str | None = None
            with collect_usage() as usage:
                try:
                    return await provider.embed(texts)
                except (Exception, asyncio.CancelledError) as exc:
                    error = describe_failure(exc)
                    raise
                finally:
                    messages = [Message(role="user", content=t) for t in texts]
                    await self._record(
                        role, messages, started, usage, None, branch_id, recorder, error
                    )

        return await self._retried(role, once)

    async def _record(
        self,
        role: str,
        messages: list[Message],
        started: float,
        usage: Usage,
        response: str | None,
        branch_id: str | None,
        recorder: Recorder | None = None,
        error: str | None = None,
    ) -> None:
        """Meter one call into the caller's recorder, else the router's. Best-effort observability:
        it must never break the call it measures."""
        record = recorder or self.recorder
        if record is None:
            return
        try:
            await record(
                LLMCall(
                    stage_tag=role,
                    prompt_hash=prompt_hash(messages),
                    latency_ms=int((time.perf_counter() - started) * 1000),
                    model=self.model_for(role),
                    tokens_in=usage.tokens_in,
                    tokens_out=usage.tokens_out,
                    branch_id=branch_id,
                    response=response[:RESPONSE_CAP] if response is not None else None,
                    error=error,
                )
            )
        except Exception as exc:
            logger.warning("metering failed for stage %s: %s", role, exc)
