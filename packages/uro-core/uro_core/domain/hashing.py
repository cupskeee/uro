"""Commit hash chaining (docs/03): commit_hash = h(parent_hash, events)."""

from __future__ import annotations

import hashlib
import json
from decimal import Decimal
from typing import Any

from uro_core.domain.events import DomainEvent

# How a commit's hash was made. 1: over each event's JSON as it happened to be ordered in memory,
# which the database doesn't keep, so it can't be recomputed from what is stored. 2 (D-138): over
# canonical JSON, so it can.
HASH_VERSION = 2


def _plain(value: Any) -> Any:
    """A JSON value as the database gives it back: JSONB keeps numbers by value, so a whole float
    too large to have kept its point (1e20) returns as an integer. Whole floats hash as integers:
    the one their JSON spells (1e23), not its binary neighbour, which `int` gives."""
    if isinstance(value, dict):
        return {k: _plain(v) for k, v in value.items()}
    if isinstance(value, list):
        return [_plain(v) for v in value]
    if isinstance(value, float) and value.is_integer():
        return int(Decimal(repr(value)))
    return value


def canonical_event(event: DomainEvent) -> str:
    """An event as JSON that reads the same before it is stored and after: keys sorted, no spaces,
    numbers by value."""
    return json.dumps(
        _plain(event.model_dump(mode="json")),
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=False,
    )


def compute_commit_hash(
    parent_hash: str | None, events: list[DomainEvent], *, version: int = HASH_VERSION
) -> str:
    """SHA-256 over the parent hash and the canonical JSON of each event.

    Chaining parent → child is what lets `uro world verify` and an export bundle's check notice a
    changed event. It has no key: it shows corruption and careless edits, not a forger who
    recomputes the chain. `version` 1 reads bundles exported before D-138."""
    h = hashlib.sha256()
    h.update((parent_hash or "").encode("utf-8"))
    for event in events:
        text = event.model_dump_json() if version == 1 else canonical_event(event)
        h.update(text.encode("utf-8"))
    return h.hexdigest()
