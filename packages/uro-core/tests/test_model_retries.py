"""A model call that fails for a passing reason is tried again, and a turn that went without
something says so (D-143)."""

from collections.abc import AsyncIterator

import httpx
import pytest
from uro_core.adapters.postgres.store import PostgresEventStore
from uro_core.domain.ids import new_id
from uro_core.errors import ProviderError
from uro_core.metering import LLMCall
from uro_core.pipeline.engine import BeatResult, Engine
from uro_core.providers.adapters.stub import StubProvider
from uro_core.providers.base import CompletionRequest, Message
from uro_core.providers.http_errors import retry_advice
from uro_core.providers.router import ProviderRouter

ASK = [Message(role="user", content="hi")]
EXTRACTED = (
    '{"actors": [{"name": "Old Maren", "role": "keeper"}], "claims": [{"statement": '
    '"Old Maren keeps the light", "subjects": ["Old Maren"], "source": "narrator"}]}'
)


class _Flaky(StubProvider):
    """Fails its first `fails` calls of the roles named."""

    def __init__(self, fails: int, *, transient: bool = True, words_first: bool = False) -> None:
        super().__init__()
        self.fails, self.transient, self.words_first = fails, transient, words_first
        self.calls = 0

    def _maybe_fail(self) -> None:
        self.calls += 1
        if self.calls <= self.fails:
            raise ProviderError("HTTP 429", transient=self.transient)

    async def complete(self, request: CompletionRequest) -> str:
        if request.stage_tag == "extractor":
            self._maybe_fail()
            return EXTRACTED
        return await super().complete(request)

    async def stream(self, request: CompletionRequest) -> AsyncIterator[str]:
        if self.words_first:
            yield "Old "
            self._maybe_fail()
        yield "Old Maren nods."


def _router(provider: StubProvider) -> ProviderRouter:
    return ProviderRouter(bindings={}, default=provider, retry_delays=(0.0, 0.0))


async def test_a_passing_failure_is_tried_again_and_each_try_is_metered() -> None:
    calls: list[LLMCall] = []

    async def record(call: LLMCall) -> None:
        calls.append(call)

    flaky = _Flaky(2)
    assert await _router(flaky).complete("extractor", ASK, recorder=record) == EXTRACTED
    assert flaky.calls == 3 and [c.error is None for c in calls] == [False, False, True]


@pytest.mark.parametrize(("fails", "transient", "calls"), [(3, True, 3), (1, False, 1)])
async def test_it_gives_up_after_three_or_at_once_when_it_wont_pass(
    fails: int, transient: bool, calls: int
) -> None:
    flaky = _Flaky(fails, transient=transient)
    with pytest.raises(ProviderError):
        await _router(flaky).complete("extractor", ASK)
    assert flaky.calls == calls


async def test_a_story_half_told_is_never_started_again() -> None:
    flaky = _Flaky(1, words_first=True)
    heard: list[str] = []
    with pytest.raises(ProviderError):
        async for chunk in _router(flaky).stream("narrator", ASK):
            heard.append(chunk)
    assert heard == ["Old "] and flaky.calls == 1


async def test_a_long_asked_for_wait_isnt_sat_through() -> None:
    class _Later(StubProvider):
        calls = 0

        async def complete(self, request: CompletionRequest) -> str:
            self.calls += 1
            raise ProviderError("HTTP 429", transient=True, retry_after=3600)

    later = _Later()
    with pytest.raises(ProviderError):
        await _router(later).complete("planner", ASK)
    assert later.calls == 1


def test_which_failures_pass() -> None:
    request = httpx.Request("POST", "https://x")

    def status(code: int, **headers: str) -> httpx.HTTPStatusError:
        response = httpx.Response(code, headers=headers, request=request)
        return httpx.HTTPStatusError("x", request=request, response=response)

    assert retry_advice(status(429, **{"retry-after": "7"})) == {
        "transient": True,
        "retry_after": 7.0,
    }
    assert [retry_advice(status(c))["transient"] for c in (529, 503, 400, 401, 404)] == [
        True,
        True,
        False,
        False,
        False,
    ]
    assert retry_advice(httpx.ConnectError("x"))["transient"]
    assert not retry_advice(httpx.ReadTimeout("x"))["transient"]
    assert not retry_advice(httpx.LocalProtocolError("x"))["transient"]


async def _play(store: PostgresEventStore, provider: StubProvider) -> tuple[BeatResult, list[str]]:
    w = await store.create_world(f"flaky {new_id()}")
    c = await store.start_campaign(
        w.world_id, w.main_branch_id, participant_id="p1", new_pc_name="Ada"
    )
    result = await Engine(store, _router(provider)).run_beat(c, "p1", "I wave.")
    return result, (await store.recent_beats(c.branch_id, 1))[0].degraded


async def test_one_rate_limit_no_longer_costs_the_turn_its_state(
    store: PostgresEventStore,
) -> None:
    result, kept = await _play(store, _Flaky(1))
    assert [c.name for c in result.created] == ["Old Maren"]
    assert result.degraded == kept == []


async def test_a_turn_whose_state_was_lost_says_so_and_keeps_saying_it(
    store: PostgresEventStore,
) -> None:
    result, kept = await _play(store, _Flaky(9))
    assert result.narration and result.created == []
    assert result.degraded == kept == ["extraction"]
