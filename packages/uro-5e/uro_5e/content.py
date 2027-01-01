"""The open rules' content (`data/*.json`, SRD 5.2.1, CC BY 4.0), indexed by id."""

from __future__ import annotations

import json
import re
from functools import cache
from importlib.resources import files
from typing import Any

Row = dict[str, Any]


def slug(name: str) -> str:
    return re.sub(r"[^a-z0-9]+", "-", name.lower().replace("’", "").replace("'", "")).strip("-")


@cache
def rows(kind: str) -> tuple[Row, ...]:
    text = (files("uro_5e") / "data" / f"{kind}.json").read_text(encoding="utf-8")
    return tuple(json.loads(text))


@cache
def table(kind: str) -> dict[str, Row]:
    return {r.get("id") or slug(r["name"]): r for r in rows(kind)}


def find(kind: str, name: str) -> Row | None:
    """A row by id or by name, however it is written."""
    return table(kind).get(slug(name))


@cache
def class_spells(name: str) -> dict[str, int]:
    """Spell id to level, for one class's list."""
    return {s["id"]: s["level"] for s in rows("spells") if name.title() in s["classes"]}


CR_VALUE = {"0": 0.0, "1/8": 0.125, "1/4": 0.25, "1/2": 0.5}


def cr_value(cr: str) -> float:
    return CR_VALUE[cr] if cr in CR_VALUE else float(cr)


def thing(name: str) -> str:
    """The id of something carried, with its kind when it has one: `spell-scroll@fireball`."""
    return "@".join(slug(part) for part in name.split("@"))
