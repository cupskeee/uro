"""D-108 (Uro Loom's request 3): backfill fills every rubric dimension, and everything it invents
is tagged `provenance=ai_backfill` where it's committed. A scripted worldsmith stands in for the
model (CI never calls a live one); it answers each dimension's ask by what the ask says."""

from __future__ import annotations

import json
from collections.abc import AsyncIterator
from pathlib import Path

from uro_core.adapters.postgres.store import PostgresEventStore
from uro_core.domain.ids import new_id
from uro_core.providers.base import CompletionRequest
from uro_core.providers.router import ProviderRouter
from uro_core.worldpack.backfill import HISTORY_LORE, backfill_gaps
from uro_core.worldpack.create import import_pack
from uro_core.worldpack.parse import parse_pack
from uro_core.worldpack.sufficiency import check_sufficiency

_REPLIES = {
    "no places yet": {
        "places": [
            {"name": "The Saltmarsh", "kind": "region", "description": "Flat, wet, wide."},
            {
                "name": "Reedholm",
                "kind": "settlement",
                "description": "Stilt houses.",
                "parent": "The Saltmarsh",
            },
            {
                "name": "The Drowned Bell",
                "kind": "site",
                "description": "A sunken chapel.",
                "parent": "Reedholm",
            },
        ]
    },
    "Nobody runs things": {
        "faction": {
            "name": "The Dyke Wardens",
            "kind": "faction",
            "description": "Keep the sea out.",
        }
    },
    "more people": {
        "people": [
            {
                "name": "Ada Fenn",
                "role": "warden-captain",
                "tier": 2,
                "place": "Reedholm",
                "group": "The Dyke Wardens",
            },
            {
                "name": "Tam Reed",
                "role": "eel-catcher",
                "tier": 2,
                "place": "The Saltmarsh",
                "group": None,
            },
            {
                "name": "Old Sile",
                "role": "bell-keeper",
                "tier": 1,
                "place": "Nowhere Known",
                "group": "Nobody",
            },
        ]
    },
    "conflict seed": {
        "stakes": "The Dyke Wardens mean to flood the outer marsh to save Reedholm.",
        "state": "active",
    },
    "no tone yet": {"tone": ["damp", "stubborn", "quiet"]},
    "no past": {
        "past": [
            "Reedholm was built on stilts after the great flood took the old town.",
            "The Dyke Wardens were sworn the year the Drowned Bell first rang under water.",
            "Ada Fenn's mother held the dyke alone for a night and was never seen again.",
            "Nobody in the Saltmarsh will say who opened the sluices that year.",
        ]
    },
}


class _Worldsmith:
    def __init__(self, replies: dict[str, object] | None = None) -> None:
        self.replies = _REPLIES if replies is None else replies
        self.asked: list[str] = []

    async def complete(self, req: CompletionRequest) -> str:
        system = req.messages[0].content
        for cue, reply in self.replies.items():
            if cue in system:
                self.asked.append(cue)
                return json.dumps(reply)
        return "not json"

    async def stream(self, req: CompletionRequest) -> AsyncIterator[str]:
        yield ""

    async def embed(self, texts: list[str]) -> list[list[float]]:
        return [[0.0] for _ in texts]


def _bare_pack(tmp_path: Path, name: str) -> Path:
    pack = tmp_path / "bare"
    pack.mkdir()
    (pack / "world.toml").write_text(f'[world]\nname = "{name}"\n')
    return pack


async def test_a_pack_with_only_a_name_is_grown_into_a_runnable_one(tmp_path: Path) -> None:
    pack = parse_pack(_bare_pack(tmp_path, "Saltmarsh"))
    before = check_sufficiency(pack)
    assert before.grade == "insufficient" and len(before.gaps) == 6
    smith = _Worldsmith()
    grown, added = await backfill_gaps(pack, ProviderRouter(bindings={}, default=smith))
    assert check_sufficiency(grown).grade == "runnable"
    assert grown.manifest.backfilled == [
        "geography",
        "power",
        "population",
        "conflict",
        "tone",
        "history",
    ]
    # every invention is tagged, and only inventions
    assert {p.provenance for p in grown.places} == {"ai_backfill"}
    assert {a.provenance for a in grown.actors} == {"ai_backfill"}
    assert grown.factions[0].provenance == "ai_backfill"
    assert grown.threads[0].provenance == "ai_backfill"
    assert {c.provenance for c in grown.claims} == {"ai_backfill"} and len(grown.claims) == 4
    # places nest by name; people are placed and affiliated by name, unknown names left out
    region, town, chapel = grown.places
    assert (region.parent, town.parent, chapel.parent) == (None, region.id, town.id)
    ada, _tam, sile = grown.actors
    assert (ada.location, ada.faction) == (town.id, grown.factions[0].id)
    assert (sile.location, sile.faction) == (None, None)
    # at most one person of standing among those invented
    assert [a.tier for a in grown.actors] == [2, 1, 1]
    # the past is claims (they reach play), named subjects linked, and its overview is lore
    assert set(grown.claims[2].subject_refs) == {ada.id}
    assert HISTORY_LORE in grown.lore and "stilts" in grown.lore[HISTORY_LORE]
    assert grown.manifest.tone == ["damp", "stubborn", "quiet"]
    assert len(added) == 3 + 1 + 3 + 1 + 1 + 4


async def test_a_dimension_the_pack_covers_is_left_alone(tmp_path: Path) -> None:
    thornwood = parse_pack(Path(__file__).resolve().parents[3] / "worlds" / "thornwood")
    smith = _Worldsmith()
    grown, _ = await backfill_gaps(thornwood, ProviderRouter(bindings={}, default=smith))
    assert smith.asked == ["conflict seed"]  # thornwood lacks only a conflict
    assert grown.places == thornwood.places and grown.actors == thornwood.actors
    assert grown.manifest.backfilled == ["conflict"]


async def test_a_reply_that_cannot_be_used_fills_nothing(tmp_path: Path) -> None:
    pack = parse_pack(_bare_pack(tmp_path, "Nowhere"))
    smith = _Worldsmith(replies={})  # every answer is "not json"
    grown, added = await backfill_gaps(pack, ProviderRouter(bindings={}, default=smith))
    assert added == [] and grown.manifest.backfilled == []
    assert check_sufficiency(grown).grade == "insufficient"


async def test_backfilled_seeds_are_committed_with_their_tags(
    tmp_path: Path, store: PostgresEventStore
) -> None:
    pack = parse_pack(_bare_pack(tmp_path, f"Saltmarsh-{new_id()}"))
    router = ProviderRouter(bindings={}, default=_Worldsmith())
    made = await import_pack(store, pack, backfill_router=router)  # insufficient, then grown
    assert made.grade == "runnable" and made.backfilled
    branch = made.world.main_branch_id
    state = (await store.query_across([branch], ["places", "actors", "factions", "claims"]))[branch]
    assert {r["provenance"] for r in state["places"]} == {"ai_backfill"}
    assert {r["provenance"] for r in state["actors"]} == {"ai_backfill"}
    assert {r["provenance"] for r in state["factions"]} == {"ai_backfill"}
    assert {r["origin"] for r in state["claims"]} == {"ai_backfill"}
    threads = await store.query_across([branch], ["threads"])
    assert {r["provenance"] for r in threads[branch]["threads"]} == {"ai_backfill"}
    # the record of what was filled is kept with the world (D-104)
    assert (await store.world_manifest(made.world.world_id))["backfilled"][0] == "geography"
    # an authored pack's entities say so
    authored = parse_pack(Path(__file__).resolve().parents[3] / "worlds" / "thornwood")
    authored.manifest.name = f"Thornwood-{new_id()}"
    world = (await import_pack(store, authored)).world
    rows = (await store.query_across([world.main_branch_id], ["places"]))[world.main_branch_id]
    assert {r["provenance"] for r in rows["places"]} == {"author"}


# --- D-129: a seed with an empty name is named, and nothing else about it changes ---

_NAMELESS = {
    "places.yaml": (
        '- {id: r1, name: "", kind: region, description: "Mountain country held by p1."}\n'
        '- {id: s1, name: "", kind: settlement, parent: r1, description: "A capital."}\n'
        '- {id: s2, name: "Oldgate", kind: settlement, parent: r1}\n'
    ),
    "factions.yaml": '- {id: p1, name: "", kind: realm, description: "A power of the dwarves."}\n',
    "actors.yaml": '- {id: a1, name: "", role: "warden", location: s1, faction: p1}\n',
}


def _nameless_pack(tmp_path: Path) -> Path:
    pack = _bare_pack(tmp_path, "Unnamed")
    (pack / "entities").mkdir()
    for name, text in _NAMELESS.items():
        (pack / "entities" / name).write_text(text)
    return pack


async def test_seeds_with_no_name_are_named_in_one_call_and_keep_everything_else(
    tmp_path: Path,
) -> None:
    from uro_core.worldpack.backfill import unnamed

    pack = parse_pack(_nameless_pack(tmp_path))
    assert unnamed(pack) == ["r1", "s1", "p1", "a1"]
    smith = _Worldsmith(
        {
            "NO NAME yet": {
                "names": [
                    {"id": "r1", "name": "  The Karhold   Peaks "},
                    {"id": "s1", "name": "Oldgate"},  # borne by another place: dropped
                    {"id": "p1", "name": "The Hold of Durgrim"},
                    {"id": "a1", "name": "Bardin"},
                    {"id": "a1", "name": "Second Try"},  # an id twice: the first stands
                    {"id": "zz", "name": "Nobody Asked"},  # not asked about: dropped
                    {"id": "s2", "name": "Renamed"},  # already named: not ours to rename
                ]
            }
        }
    )
    named, added = await backfill_gaps(
        pack, ProviderRouter(bindings={}, default=smith), only=frozenset({"names"})
    )
    assert smith.asked == ["NO NAME yet"]  # one call, and `only` kept every other filler out
    assert [p.name for p in named.places] == ["The Karhold Peaks", "", "Oldgate"]
    assert named.factions[0].name == "The Hold of Durgrim" and named.actors[0].name == "Bardin"
    assert unnamed(named) == ["s1"]
    assert named.manifest.backfilled == ["names"]
    assert added == [
        "name (place r1): The Karhold Peaks",
        "name (group p1): The Hold of Durgrim",
        "name (person a1): Bardin",
    ]
    # the thing is still its author's: only the name is the machine's
    assert {p.provenance for p in named.places} == {"author"}
    assert (named.places[1].parent, named.actors[0].location) == ("r1", "s1")


async def test_the_model_is_shown_what_each_unnamed_thing_is(tmp_path: Path) -> None:
    seen: list[str] = []

    class _Looking(_Worldsmith):
        async def complete(self, req: CompletionRequest) -> str:
            seen.append(req.messages[0].content)
            return await super().complete(req)

    pack = parse_pack(_nameless_pack(tmp_path))
    await backfill_gaps(
        pack,
        ProviderRouter(bindings={}, default=_Looking({"NO NAME yet": {"names": []}})),
        only=frozenset({"names"}),
    )
    assert "- r1: a place (region). Mountain country held by p1." in seen[0]
    assert "- s1: a place (settlement, inside r1). A capital." in seen[0]
    assert "- a1: a person (warden, found at s1, of p1)." in seen[0]


async def test_a_world_with_nameless_things_is_refused_unless_backfill_names_them(
    store: PostgresEventStore, tmp_path: Path
) -> None:
    import pytest
    from uro_core.errors import PackError

    pack = parse_pack(_nameless_pack(tmp_path))
    pack = pack.model_copy(
        update={
            "manifest": pack.manifest.model_copy(
                update={"name": f"Unnamed {new_id()[:6]}", "tone": ["plain"]}
            )
        }
    )
    with pytest.raises(PackError, match="have no name"):
        await import_pack(store, pack)
    replies = dict(_REPLIES)
    replies["NO NAME yet"] = {
        "names": [
            {"id": "r1", "name": "The Karhold Peaks"},
            {"id": "s1", "name": "Durgrim"},
            {"id": "p1", "name": "The Hold of Durgrim"},
            {"id": "a1", "name": "Bardin"},
        ]
    }
    router = ProviderRouter(bindings={}, default=_Worldsmith(replies))
    result = await import_pack(store, pack, backfill_router=router)
    places = await store.list_places(result.world.main_branch_id)
    assert {p.name for p in places} >= {"The Karhold Peaks", "Durgrim", "Oldgate"}
    assert "name (place s1): Durgrim" in result.backfilled
