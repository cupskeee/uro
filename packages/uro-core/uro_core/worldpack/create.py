"""Create a world from a pack, and seed its history (docs/09) — the one path behind
`uro world create|seed` and `POST /worlds/create`, `POST /worlds/{w}/seed`, so the CLI and the
server can't drift on what an import checks or commits.
"""

from __future__ import annotations

from pydantic import BaseModel

from uro_core.engines.history import seed_history
from uro_core.errors import PackError
from uro_core.ports.projections import EngineStore
from uro_core.providers.router import ProviderRouter
from uro_core.rulesets import registry
from uro_core.rulesets.base import CharSpec, CharSpecError, build_character, threat_problem
from uro_core.rulesets.rng import Rng
from uro_core.timeline.models import World
from uro_core.worldpack.backfill import backfill_gaps, unnamed
from uro_core.worldpack.importer import pack_to_events
from uro_core.worldpack.models import WorldManifest, WorldPack
from uro_core.worldpack.sufficiency import check_sufficiency


class PackImport(BaseModel):
    world: World
    grade: str  # the sufficiency grade the world was created at (after any backfill)
    backfilled: list[str]  # what AI backfill added and committed (tagged ai_backfill)


class SeedResult(BaseModel):
    commit_id: str
    groups: int  # power groups seeded (houses, companies, clans — the pack's words, D-97)
    wars: int


def ruleset_problem(pack: WorldPack) -> str | None:
    """Why this build can't play the pack's `[ruleset]` — an unknown id, or settings the ruleset
    refuses (D-62) — or None. Shared by validate and import, so both judge a pack the same way."""
    decl = pack.manifest.ruleset
    try:
        ruleset = registry.resolve(decl.id, decl.version, decl.config)
    except KeyError as exc:
        return str(exc.args[0])
    except ValueError as exc:
        return str(exc)
    # every actor's spec builds under the pack's ruleset (D-112), so a typo fails here, loudly,
    # instead of quietly falling back to a default sheet in the actor's first fight
    for a in pack.actors:
        why = threat_problem(ruleset, a.threat)
        if why is not None:
            return f"actor {a.id!r}: {why}"
        if a.spec or a.threat:
            try:
                build_character(ruleset, CharSpec(data=a.spec, threat=a.threat), Rng(0))
            except CharSpecError as exc:
                return f"actor {a.id!r}: its spec doesn't build under {ruleset.id}: {exc}"
    for c in pack.characters:  # suggested player characters (D-113), the same rule
        try:
            build_character(ruleset, CharSpec(data=c.spec), Rng(0))
        except CharSpecError as exc:
            return f"suggested character {c.id!r}: its spec doesn't build under {ruleset.id}: {exc}"
    return None


async def import_pack(
    store: EngineStore, pack: WorldPack, *, backfill_router: ProviderRouter | None = None
) -> PackImport:
    """Commit a parsed pack as a new world. Refuses (PackError) a pack whose ruleset this build
    can't play (an unknown id, or bad `[ruleset.config]` settings) — else the world commits fine
    and only fails at the first campaign — or one graded insufficient. With `backfill_router`, a
    pack's gaps are AI-filled first (every dimension, D-108) and the fills are committed, tagged
    `provenance=ai_backfill` (a live LLM call per gap); it's refused if it stays insufficient."""
    problem = ruleset_problem(pack)
    if problem is not None:
        raise PackError(f"pack declares a ruleset this build can't play: {problem}")
    # generate_population stands in for seeded actors only while play may create them (D-49)
    makes_people = (await store.get_extraction_policy()).extract_actors
    report = check_sufficiency(pack, play_creates_actors=makes_people)
    added: list[str] = []
    # Backfill can fill every dimension, places and people included (D-108), so an insufficient
    # pack gets the attempt too; it's refused below if the gaps remain.
    # A pack that suggests no characters gets them too (D-113), even when it is runnable.
    # Seeds with an empty name are named by it as well (D-129).
    if backfill_router is not None and (
        report.grade != "runnable" or not pack.characters or unnamed(pack)
    ):
        pack, added = await backfill_gaps(
            pack, backfill_router, report=report, play_creates_actors=makes_people
        )
        report = check_sufficiency(pack, play_creates_actors=makes_people)
    nameless = unnamed(pack)
    if nameless:  # a place or person called "" can be neither told of nor recalled (D-129)
        shown = ", ".join(nameless[:8]) + (f" and {len(nameless) - 8} more" if nameless[8:] else "")
        raise PackError(
            f"{len(nameless)} seeded thing(s) have no name ({shown}): name them, or import with "
            "backfill to have them named"
        )
    if report.grade == "insufficient":
        raise PackError(f"pack is INSUFFICIENT to run: {'; '.join(report.gaps)}")
    world = await store.create_world(
        pack.manifest.name,
        tone=pack.manifest.tone,
        prompt_overrides=pack.prompts,
        ruleset_id=pack.manifest.ruleset.id,
        ruleset_version=pack.manifest.ruleset.version,
        ruleset_config=pack.manifest.ruleset.config,
        rule_pack=pack.rule_pack.model_dump() if pack.rule_pack else {},
        clock=pack.manifest.clock.model_dump(exclude_defaults=True),
        pacing=pack.manifest.pacing.model_dump(exclude_defaults=True),
        starting_gear=[
            g if isinstance(g, str) else g.model_dump() for g in pack.manifest.starting_gear
        ],
        characters=[c.model_dump() for c in pack.characters],
        description=pack.manifest.description,
        # only a declaration the pack made (its `[content]` table), never the defaults (D-104)
        content=(
            pack.manifest.content.model_dump()
            if "content" in pack.manifest.model_fields_set
            else {}
        ),
        manifest=pack.manifest.model_dump(mode="json"),
        extra_events=pack_to_events(pack),
    )
    return PackImport(world=world, grade=report.grade, backfilled=added)


async def seed_world(
    store: EngineStore, world: World, pack: WorldPack | None, seed: int
) -> SeedResult:
    """Layer a seed-dependent past (History, emitter H) onto a world's main branch, from the
    manifest the world keeps (D-104). A world made before worlds kept their manifest needs `pack`:
    the one it was created from (a different pack would seed another world's history here). Same
    manifest + a different seed → a different history on the same geography."""
    if pack is not None:
        if pack.manifest.name != world.name:
            raise PackError(f"this pack is {pack.manifest.name!r}, but the world is {world.name!r}")
        manifest = pack.manifest
    else:
        kept = await store.world_manifest(world.world_id)
        if not kept:
            raise PackError(
                f"world {world.name!r} keeps no manifest (made without a pack, or before worlds "
                "kept theirs): give the pack it was created from"
            )
        try:
            manifest = WorldManifest(**kept)
        except ValueError as exc:
            raise PackError(
                f"the manifest world {world.name!r} keeps no longer reads: {exc}"
            ) from exc
    events = seed_history(manifest, Rng(seed))
    commit = await store.append_beat(world.main_branch_id, events)
    wars = [e for e in events if e.event_type == "EdgeAdded"]
    return SeedResult(
        commit_id=commit.commit_id,
        groups=sum(1 for e in events if e.event_type == "FactionCreated"),
        wars=sum(1 for e in wars if e.payload.get("rel_type") == "at_war_with"),
    )
