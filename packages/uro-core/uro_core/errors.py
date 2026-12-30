"""Engine error types.

Kept minimal in Phase 0; the pipeline's full failure taxonomy is docs/13.
"""

from __future__ import annotations


class UroError(Exception):
    """Base for all engine errors."""


class ProviderError(UroError):
    """An LLM provider failed — transport error, non-200, or an in-band error frame. A failure that
    still produced text (output truncated at max_tokens) carries it as `partial_response`, so the
    metering router can store it (D-66 review). `detail` is a reason SAFE to show an operator or
    store: an HTTP status and the provider's own error type and message, never the exception text
    or a request header (D-110). None when the adapter had nothing safe to say. `transient` says the
    same call may well work in a moment (a rate limit, an overloaded or unreachable server), and
    `retry_after` how many seconds the provider asked to wait: the router tries again (D-143).
    `unsupported` says the provider doesn't do this at all (a chat model asked for embeddings):
    a setting, not a call gone wrong."""

    def __init__(
        self,
        *args: object,
        partial_response: str | None = None,
        detail: str | None = None,
        transient: bool = False,
        retry_after: float | None = None,
        unsupported: bool = False,
    ) -> None:
        super().__init__(*args)
        self.partial_response = partial_response
        self.detail = detail
        self.transient = transient
        self.retry_after = retry_after
        self.unsupported = unsupported


class EmptyNarrationError(UroError):
    """A beat produced no narration; it must not enter the append-only log."""


class PlannerError(UroError):
    """The planner could not produce a valid plan after re-asks; the beat is unrunnable
    (docs/13: a beat without a plan fails, retryable as a fresh beat)."""


class StaleStateError(UroError, ValueError):
    """A commit was worked out from state that another commit has changed since (D-139). Nothing was
    saved: read again and redo it."""


class UnboundParticipantError(UroError):
    """A participant with no PC tried to take a beat in a PARTY campaign (OQ-7/D-31). In solo the
    beat falls back to the one PC; in a party it must NOT silently drive another player's PC — the
    participant must `uro campaign join` first. Fails the beat cleanly instead of misattributing."""


class PackError(UroError):
    """A world pack is malformed — bad TOML/YAML, a missing manifest, or a schema violation
    (docs/09). Raised by the parser with a message an author can act on."""


class ExportError(UroError):
    """An export bundle failed hash-chain verification — a commit's recomputed hash does not
    match the bundle's stored hash, i.e. the bundle was altered in transit (docs/03, 07)."""
