"""The ground a fight is on: five-foot squares, walls, distance, cover, paths and areas.

Squares are `(x, y)`. Distance is the rules' own (a diagonal counts as one square). Height isn't
kept: something in the air is on the square below it, and `flying` decides who can reach it.
"""

from __future__ import annotations

import heapq
from collections.abc import Callable, Collection, Iterable
from typing import Any

from uro_core.rulesets.rng import Rng

Cell = tuple[int, int]
WIDTH, HEIGHT = 26, 16
SIZE = {"tiny": 1, "small": 1, "medium": 1, "large": 2, "huge": 3, "gargantuan": 4}


def cells_of(pos: Cell, size: int) -> list[Cell]:
    return [(pos[0] + i, pos[1] + j) for i in range(size) for j in range(size)]


def gap(a: Cell, a_size: int, b: Cell, b_size: int) -> int:
    """Feet between two creatures: 5 when they stand side by side."""
    dx = max(b[0] - (a[0] + a_size - 1), a[0] - (b[0] + b_size - 1), 0)
    dy = max(b[1] - (a[1] + a_size - 1), a[1] - (b[1] + b_size - 1), 0)
    return 5 * max(dx, dy)


def ground(rng: Rng) -> tuple[str, list[Cell], list[Cell]]:
    """A small place to fight in: its kind, its walls and its rough ground."""
    kind = ("open ground", "a room with pillars", "woods", "a street", "a cave")[rng.die(5) - 1]
    walls: set[Cell] = set()
    rough: set[Cell] = set()
    middle = [(x, y) for x in range(9, WIDTH - 9) for y in range(1, HEIGHT - 1)]
    if kind == "a room with pillars":
        for x in (10, 15):
            for y in (4, 11):
                walls |= {(x, y), (x, y + 1)}
    elif kind == "woods":
        walls |= {rng.choice(middle) for _ in range(9)}
        rough |= {rng.choice(middle) for _ in range(18)}
    elif kind == "a street":
        walls |= {(x, y) for x in range(9, 13) for y in (2, 3)}
        rough |= {rng.choice(middle) for _ in range(6)}
    elif kind == "a cave":
        for _ in range(4):
            x, y = rng.choice(middle)
            walls |= {(x, y), (x, y + 1), (x + 1, y)}
        rough |= {rng.choice(middle) for _ in range(14)}
    # a way through always stays open
    lane = {(x, y) for x in range(WIDTH) for y in (HEIGHT // 2 - 1, HEIGHT // 2, HEIGHT // 2 + 1)}
    return kind, sorted(walls - lane), sorted(rough - walls)


def line(a: Cell, b: Cell) -> list[Cell]:
    """The squares a straight line passes, both ends left out."""
    n = max(abs(b[0] - a[0]), abs(b[1] - a[1]))
    out = []
    for i in range(1, n):
        x, y = a[0] + (b[0] - a[0]) * i / n, a[1] + (b[1] - a[1]) * i / n
        out.append((int(x + 0.5), int(y + 0.5)))
    return out


def inside(c: Cell) -> bool:
    return 0 <= c[0] < WIDTH and 0 <= c[1] < HEIGHT


def paths(
    start: Cell,
    size: int,
    budget: float,
    blocked: Callable[[Cell], bool],
    cost: Callable[[Cell], float],
    walls: Collection[Cell] = (),
) -> dict[Cell, tuple[float, Cell | None]]:
    """Every square reachable for `budget` feet, with its cost and the square before it."""
    seen: dict[Cell, tuple[float, Cell | None]] = {start: (0, None)}
    heap: list[tuple[float, Cell]] = [(0, start)]
    while heap:
        spent, at = heapq.heappop(heap)
        if spent > seen[at][0]:
            continue
        for dx in (-1, 0, 1):
            for dy in (-1, 0, 1):
                to = (at[0] + dx, at[1] + dy)
                if to == at:
                    continue
                body = cells_of(to, size)
                if any(not inside(c) or blocked(c) for c in body):
                    continue
                if walls and dx and dy:  # no cutting the corner of a wall
                    sides = (*cells_of((to[0], at[1]), size), *cells_of((at[0], to[1]), size))
                    if any(c in walls for c in sides):
                        continue
                total = spent + 5 * max(cost(c) for c in body)
                if total <= budget and (to not in seen or total < seen[to][0]):
                    seen[to] = (total, at)
                    heapq.heappush(heap, (total, to))
    return seen


def trail(seen: dict[Cell, tuple[float, Cell | None]], to: Cell) -> list[Cell]:
    out: list[Cell] = []
    at: Cell | None = to
    while at is not None:
        out.append(at)
        at = seen[at][1]
    return out[::-1]


def area_cells(area: dict[str, Any], origin: Cell, toward: Cell, origin_size: int = 1) -> set[Cell]:
    """The squares an area covers. A cone, line or caster's cube leaves `origin` toward `toward`;
    the rest are centred on it."""
    shape, n = area["shape"], max(1, int(area["size"]) // 5)
    out: set[Cell] = set()
    body = cells_of(origin, origin_size)
    if shape in ("cone", "line") or (shape == "cube" and toward != origin):
        # it leaves from the edge of a big creature, not from its corner
        origin = nearest(body, toward) or origin
    if shape in ("sphere", "cylinder"):
        for x in range(origin[0] - n, origin[0] + n + 1):
            for y in range(origin[1] - n, origin[1] + n + 1):
                if (x - origin[0]) ** 2 + (y - origin[1]) ** 2 <= (n + 0.3) ** 2:
                    out.add((x, y))
    elif shape == "emanation":
        for x in range(origin[0] - n, origin[0] + origin_size + n):
            for y in range(origin[1] - n, origin[1] + origin_size + n):
                out.add((x, y))
    elif shape == "cube" and toward == origin:
        half = n // 2
        out = {(origin[0] - half + i, origin[1] - half + j) for i in range(n) for j in range(n)}
    else:
        dx, dy = toward[0] - origin[0], toward[1] - origin[1]
        long = max(abs(dx), abs(dy)) or 1
        ux, uy = dx / long, dy / long
        norm = (ux * ux + uy * uy) ** 0.5 or 1
        ux, uy = ux / norm, uy / norm
        half_width = max(1, int(area.get("width", 5)) // 5) / 2
        reach = n + origin_size
        for x in range(origin[0] - reach, origin[0] + reach + 1):
            for y in range(origin[1] - reach, origin[1] + reach + 1):
                rx, ry = x - origin[0], y - origin[1]
                ahead, side = rx * ux + ry * uy, abs(-rx * uy + ry * ux)
                if ahead <= 0.4 or ahead > n + 0.5:
                    continue
                if (
                    (shape == "cone" and side <= ahead / 2 + 0.3)
                    or (shape == "line" and side <= half_width + 0.1)
                    or (shape == "cube" and side <= n / 2)
                ):
                    out.add((x, y))
        out -= set(body)
    return {c for c in out if inside(c)}


def across(area: dict[str, Any], caster: Cell, at: Cell, along: Cell | None) -> set[Cell]:
    """A wall's squares: centred on `at`, toward `along` or else across the caster's way."""
    n, wide = max(1, int(area["size"]) // 5), max(1, int(area.get("width", 5)) // 5)
    dx, dy = at[0] - caster[0], at[1] - caster[1]
    ux, uy = (0.0, 1.0) if abs(dx) >= abs(dy) else (1.0, 0.0)
    if along is not None and along != at:
        long = max(abs(along[0] - at[0]), abs(along[1] - at[1]))
        ux, uy = (along[0] - at[0]) / long, (along[1] - at[1]) / long
    sx, sy = (1, 0) if abs(uy) >= abs(ux) else (0, 1)
    out = {
        (int(at[0] + ux * i + 0.5) + sx * j, int(at[1] + uy * i + 0.5) + sy * j)
        for i in range(-(n // 2), n - n // 2)
        for j in range(-(wide // 2), wide - wide // 2)
    }
    return {c for c in out if inside(c)}


def nearest(cells: Iterable[Cell], to: Cell) -> Cell | None:
    return min(cells, key=lambda c: (max(abs(c[0] - to[0]), abs(c[1] - to[1])), c), default=None)
