"""Entry point for the `uro` command. Command surface per docs/08-api-and-sessions.md.

Phase 0 subset: version, db migrate, world new, play.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import sys
import time
import webbrowser
from collections.abc import AsyncIterator, Awaitable, Callable
from functools import partial
from pathlib import Path
from typing import Any

import typer
from dotenv import find_dotenv, load_dotenv
from uro_core.adapters.postgres.store import PostgresEventStore
from uro_core.pipeline.encounter import ChoiceRefused, TurnChoice
from uro_core.pipeline.engine import BeatMechanics, BeatResult, Engine, rules_first
from uro_core.ports.model_registry import ROLES
from uro_core.providers.router import ProviderRouter
from uro_core.rulesets import registry
from uro_core.rulesets.base import CharSpec, CharSpecError, Ruleset, threat_scale
from uro_core.rulesets.rng import Rng
from uro_core.timeline.gear import starting_gear
from uro_core.timeline.models import FORK_TIME_SKIP, Campaign, World

from uro_cli.wiring import (
    build_router,
    build_router_from_registry,
    build_ruleset,
    build_store,
    connect_store,
    parse_role_models,
)

# Load a local `.env` (found from the CURRENT WORKING DIR, walking up) into the environment before
# any command reads it — so `URO_SECRET_KEY` / provider keys / `URO_DATABASE_URL` need only live in
# `.env`, not be exported by hand. `usecwd=True` so it finds the `.env` where you RUN `uro`, not the
# installed package dir. Precedence preserved: an exported env var wins (dotenv never overrides). No
# `.env` → find_dotenv returns "" → a harmless no-op.
load_dotenv(find_dotenv(usecwd=True))

app = typer.Typer(no_args_is_help=True, help="Uro Engine — reference client.")
db_app = typer.Typer(no_args_is_help=True, help="Database management.")
world_app = typer.Typer(no_args_is_help=True, help="World and campaign management.")
branch_app = typer.Typer(no_args_is_help=True, help="Branch and timeline management (docs/03).")
campaign_app = typer.Typer(no_args_is_help=True, help="Campaign lifecycle over branches.")
codex_app = typer.Typer(
    no_args_is_help=True, help="Player codex — out-of-world notes that survive a fork (docs/18 B8)."
)
token_app = typer.Typer(
    no_args_is_help=True, help="Runtime session tokens against a running server (docs/18 B10)."
)
provider_app = typer.Typer(
    no_args_is_help=True,
    help="Model connections — the DB-backed LLM provider registry (D-47, docs/20).",
)
credential_app = typer.Typer(
    no_args_is_help=True,
    help="Stored credentials — the encrypted API keys / OAuth logins that connections link to.",
)
outbox_app = typer.Typer(
    no_args_is_help=True,
    help="The transactional outbox — publish committed beats to other processes (D-57).",
)
ruleset_app = typer.Typer(no_args_is_help=True, help="The built-in ruleset registry (docs/06).")
rules_app = typer.Typer(
    no_args_is_help=True, help="World rules (rules.yaml / agendas.yaml): their grammar (docs/17)."
)
policy_app = typer.Typer(
    no_args_is_help=True,
    help="Which emergent world state play may create — the instance's extraction policy (D-49).",
)
memory_app = typer.Typer(
    no_args_is_help=True, help="Semantic memory — the beat index recall searches (docs/04)."
)
app.add_typer(db_app, name="db")
app.add_typer(world_app, name="world")
app.add_typer(branch_app, name="branch")
app.add_typer(campaign_app, name="campaign")
app.add_typer(codex_app, name="codex")
app.add_typer(token_app, name="token")
app.add_typer(provider_app, name="provider")
provider_app.add_typer(credential_app, name="credential")
app.add_typer(outbox_app, name="outbox")
app.add_typer(ruleset_app, name="ruleset")
app.add_typer(rules_app, name="rules")
app.add_typer(policy_app, name="extraction-policy")
app.add_typer(memory_app, name="memory")

# The engine roles a connection can back (resolved by the ProviderRouter) — shared with the server.
_ROLES = tuple(sorted(ROLES))

PARTICIPANT = "player-1"  # Phase 0 is single-player; participants arrive in Phase 5.


@contextlib.asynccontextmanager
async def _metered(router: ProviderRouter) -> AsyncIterator[ProviderRouter]:
    """Meter a command's model calls when the database is reachable (D-66). Best effort: `world
    backfill` and `world probe` work on a pack file alone, so a down database never stops them —
    their calls just go unrecorded."""
    store: PostgresEventStore | None = None
    try:
        connecting = build_store()
        await asyncio.wait_for(connect_store(connecting), timeout=5)
        store = connecting
    except Exception:
        pass  # no database: run unmetered
    if store is not None:
        router.recorder = store.record_llm_call
    try:
        yield router
    finally:
        if store is not None:
            await store.close()


async def _play_creates_actors() -> bool:
    """Whether this instance lets play create actors (its extraction policy, D-49), read best
    effort like `_metered`: with no database, the default (on), as a pure parse assumes."""
    try:
        store = build_store()
        await asyncio.wait_for(connect_store(store), timeout=5)
    except Exception:
        return True
    try:
        return (await store.get_extraction_policy()).extract_actors
    finally:
        await store.close()


def _require_migrated(store: PostgresEventStore) -> None:
    """Refuse to serve a database this code's migrations haven't all reached: it would fail at
    the first write that needs a new column, mid-play. Names what's pending and the fix."""

    async def _pending() -> list[str]:
        await connect_store(store)
        try:
            return await store.pending_migrations()
        finally:
            await store.close()

    pending = asyncio.run(_pending())
    if pending:
        typer.echo(
            f"error: the database is missing {len(pending)} migration(s) this code needs: "
            f"{', '.join(pending)}. Run `uro db migrate` first.",
            err=True,
        )
        raise typer.Exit(1)


def _run_async(coro_factory) -> None:  # type: ignore[no-untyped-def]
    """Run an async command, turning config/credential/lookup errors into a clean message."""
    try:
        asyncio.run(coro_factory())
    except (RuntimeError, ValueError, KeyError) as exc:
        typer.echo(f"error: {exc}", err=True)
        raise typer.Exit(1) from exc


def _resolve_router(store: PostgresEventStore, provider: str, model: str | None):  # type: ignore[no-untyped-def]
    """Resolve the ProviderRouter for `serve`: the DB model-connection registry (D-47) wins if it
    has usable bindings, else the `--provider`/`uro.toml` seed. This first DB touch also serves as
    the preflight. Returns (router, source_label). Raises DatabaseUnavailable if the DB is down and
    RuntimeError/ValueError if a CONFIGURED registry can't be built (bad KEK, missing key)."""

    async def _read() -> ProviderRouter | None:
        await connect_store(store)
        try:
            return await build_router_from_registry(store)
        finally:
            await store.close()

    registry_router = asyncio.run(_read())
    if registry_router is not None:
        return registry_router, "DB model-connection registry (D-47)"
    return build_router(provider, model), f"seed (provider={provider})"


async def _world_or_exit(store: PostgresEventStore, ident: str) -> World:
    """Resolve a world by id or name, or exit 1 with a clean message. World names aren't unique
    (importing a pack twice makes two): an ambiguous name is refused with the ids to choose from,
    never resolved to an arbitrary one."""
    world = await store.get_world(ident)
    if world is not None:
        return world
    named = [w for w in await store.list_worlds() if w.name == ident]
    if len(named) > 1:
        ids = ", ".join(w.world_id for w in named)
        typer.echo(f"{len(named)} worlds are named {ident!r} — give an id: {ids}", err=True)
        raise typer.Exit(1)
    if not named:
        typer.echo(f"no such world: {ident}", err=True)
        raise typer.Exit(1)
    return named[0]


async def _time_skip_ruleset(pick: Awaitable[Ruleset]) -> Ruleset | None:
    """The ruleset a time-skip's downtime runs under. A world whose ruleset can't be built (a plugin
    that's missing or broken) still gets its time-skip and agendas — just no downtime rules."""
    try:
        return await pick
    except (KeyError, ValueError) as exc:
        typer.echo(
            f"warning: no downtime rules — the world's ruleset can't be built: {exc}", err=True
        )
        return None


def _json_option(raw: str | None, flag: str) -> dict[str, Any] | None:
    """A JSON-object option (`--spec`, `--ruleset-config`): inline JSON, or `@path` to a file."""
    if raw is None:
        return None
    try:
        text = Path(raw[1:]).read_text() if raw.startswith("@") else raw
        value = json.loads(text)
    except (OSError, ValueError) as exc:
        typer.echo(f"{flag}: not a JSON object ({exc})", err=True)
        raise typer.Exit(2) from exc
    if not isinstance(value, dict):
        typer.echo(f"{flag}: not a JSON object", err=True)
        raise typer.Exit(2)
    return value


def _json_list_option(raw: str | None, flag: str) -> list[Any] | None:
    """A JSON-array option (`--holdings`): inline JSON, or `@path` to a file."""
    if raw is None:
        return None
    try:
        value = json.loads(Path(raw[1:]).read_text() if raw.startswith("@") else raw)
    except (OSError, ValueError) as exc:
        typer.echo(f"{flag}: not a JSON list ({exc})", err=True)
        raise typer.Exit(2) from exc
    if not isinstance(value, list):
        typer.echo(f"{flag}: not a JSON list", err=True)
        raise typer.Exit(2)
    return value


def _echo_refused(exc: Exception) -> None:
    """A refused start, join or build, with each spec problem on its own line (D-112)."""
    if isinstance(exc, CharSpecError):
        typer.echo("the character can't be built:", err=True)
        for p in exc.problems:
            where = ".".join(str(x) for x in p.loc)
            typer.echo(f"  {where + ': ' if where else ''}{p.message}", err=True)
    else:
        typer.echo(f"error: {exc.args[0] if exc.args else exc}", err=True)


def _build_pc_sheet(ruleset: Ruleset) -> dict[str, Any]:
    """A default character sheet from the world's bound ruleset (with the world's settings), so
    every PC can be checked (docs/06) — a PbtA world mints a PbtA sheet."""
    return ruleset.new_character(CharSpec(), Rng(0))


@app.callback()
def main() -> None:
    """Uro Engine — play, dry-run, and dev tools against the engine."""


@app.command()
def version() -> None:
    """Print engine and client versions."""
    import uro_core

    import uro_cli

    typer.echo(f"uro-cli {uro_cli.__version__} / uro-core {uro_core.__version__}")


@db_app.command("migrate")
def db_migrate() -> None:
    """Apply pending database migrations."""

    async def _run() -> None:
        store = build_store()
        await connect_store(store)
        try:
            applied = await store.migrate()
        finally:
            await store.close()
        if applied:
            typer.echo(f"applied: {', '.join(applied)}")
        else:
            typer.echo("already up to date")

    _run_async(_run)


@db_app.command("rebuild-projections")
def db_rebuild_projections(
    world: str = typer.Option(None, "--world", help="one world (name or id); default: every world"),
) -> None:
    """Rebuild projections from history (D-102): after `uro db migrate` adds a projection column
    (027: each thread's development and beat counts), so campaigns played before it count their
    whole past. Drops the world's snapshots (a cache) and replays each branch. Run it while the
    world isn't being played."""

    async def _run() -> None:
        store = build_store()
        await connect_store(store)
        try:
            world_id = (await _world_or_exit(store, world)).world_id if world else None
            done = await store.rebuild_projections(world_id)
        finally:
            await store.close()
        typer.echo(
            f"rebuilt {done['branches']} branches in {done['worlds']} worlds "
            f"({done['snapshots_dropped']} snapshots dropped; new ones form as play goes on)"
        )

    _run_async(_run)


@world_app.command("new")
def world_new(
    name: str,
    ruleset: str = typer.Option(
        "", "--ruleset", help="a built-in ruleset id (`uro ruleset list`); default uro-basic"
    ),
    pc: str = typer.Option("Player", "--pc", help="the player character's name"),
    description: str = typer.Option(
        "", "--description", help="a short pitch for whoever lists the world (D-104)"
    ),
    content_rating: str = typer.Option(
        None,
        "--content-rating",
        help="declare the world's content ceiling: none | mild | mature | explicit (D-104)",
    ),
) -> None:
    """Create a world (+ its main branch) and a ready-to-play campaign with a default,
    sheeted PC. Prints the campaign id."""

    async def _run() -> None:
        from uro_core.worldpack.models import ContentDecl

        rs = build_ruleset(ruleset)  # an unknown id fails here, before any write
        content = (
            ContentDecl.model_validate({"rating": content_rating}).model_dump()
            if content_rating
            else None
        )
        sheet, ruleset_id = _build_pc_sheet(rs), rs.id
        store = build_store()
        await connect_store(store)
        try:
            world = await store.create_world(
                name, ruleset_id=ruleset, description=description, content=content
            )
            campaign = await store.start_campaign(
                world.world_id,
                world.main_branch_id,
                participant_id=PARTICIPANT,
                new_pc_name=pc,
                pc_sheet=sheet,
                starting_items=await starting_gear(store, world.main_branch_id),
                ruleset_id=ruleset_id,
            )
        finally:
            await store.close()
        typer.echo(f"world:    {world.world_id}  ({name})")
        typer.echo(f"campaign: {campaign.campaign_id}  (PC: {pc})")
        typer.echo(f"\nplay it:  uro play {campaign.campaign_id}")

    _run_async(_run)


@world_app.command("parse")
def world_parse(path: str) -> None:
    """Print the pack at <path> as Uro reads it, as JSON (D-105): the manifest with every default
    filled in, the seeds, lore, prompt files and rule pack. Nothing is imported."""
    from uro_core.errors import PackError
    from uro_core.worldpack.parse import parse_pack

    try:
        pack = parse_pack(path)
    except PackError as exc:
        typer.echo(f"error: {exc}", err=True)
        raise typer.Exit(1) from exc
    typer.echo(json.dumps(pack.model_dump(mode="json"), indent=2))


@world_app.command("validate")
def world_validate(path: str) -> None:
    """Parse a world pack and report its sufficiency (docs/09) — the creator loop, no import."""
    from uro_core.errors import PackError
    from uro_core.worldpack.create import ruleset_problem
    from uro_core.worldpack.parse import parse_pack
    from uro_core.worldpack.sufficiency import check_sufficiency

    try:
        pack = parse_pack(path)
    except PackError as exc:
        typer.echo(f"error: {exc}", err=True)
        raise typer.Exit(1) from exc
    report = check_sufficiency(pack)
    typer.echo(
        f"world: {pack.manifest.name}  "
        f"({len(pack.places)} places, {len(pack.actors)} actors, "
        f"{len(pack.factions)} factions, {len(pack.threads)} conflict seeds)"
    )
    typer.echo(f"grade: {report.grade.upper()}")
    for d in report.dimensions:
        typer.echo(f"  {'ok ' if d.ok else 'GAP'} {d.name:<10} {d.detail}")
    # Catch a bad ruleset id or settings at VALIDATE, not at `campaign new` (phase-6 review, D-62).
    problem = ruleset_problem(pack)
    rid = pack.manifest.ruleset.id
    typer.echo(f"  ok  ruleset    {rid}" if problem is None else f"  GAP ruleset    {problem}")
    if report.grade != "runnable":
        typer.echo("\ngaps to fix (or run backfill):")
        for g in report.gaps:
            typer.echo(f"  - {g}")


@world_app.command("create")
def world_create(
    path: str,
    backfill: bool = typer.Option(
        False, "--backfill", help="AI-fill gaps before import (committed, tagged ai_backfill)"
    ),
    provider: str = typer.Option("openai", help="provider for --backfill"),
    model: str = typer.Option(None, help="model id for the worldsmith role (with --backfill)"),
) -> None:
    """Import a world pack (docs/09): validate, then commit the authored (and, with --backfill,
    AI-filled) seeds as a new world."""

    async def _run() -> None:
        from uro_core.errors import PackError
        from uro_core.worldpack.create import import_pack
        from uro_core.worldpack.parse import parse_pack
        from uro_core.worldpack.sufficiency import check_sufficiency

        store = build_store()
        try:
            pack = parse_pack(path)
            await connect_store(store)
            # build the provider only when a gap needs it (a runnable pack needs no key), graded
            # as the import grades it: with this instance's extraction policy (D-108 review)
            makes_people = (await store.get_extraction_policy()).extract_actors
            needs_fill = (
                backfill
                and check_sufficiency(pack, play_creates_actors=makes_people).grade != "runnable"
            )
            router = build_router(provider, model) if needs_fill else None
            if router is not None:  # the backfill's calls are metered like any other (D-66)
                router.recorder = store.record_llm_call
            result = await import_pack(store, pack, backfill_router=router)
        except PackError as exc:
            typer.echo(f"error: {exc}", err=True)
            raise typer.Exit(1) from exc
        finally:
            await store.close()
        world = result.world
        typer.echo(f"world: {world.world_id}  ({world.name}, grade {result.grade})")
        for a in result.backfilled:
            typer.echo(f"  backfilled + committed: {a}")
        if pack.manifest.history.vocabulary is not None:  # D-97: seeding speaks the pack's words
            typer.echo(f"seed history:  uro world seed {world.world_id} --seed 42")

    _run_async(_run)


@world_app.command("seed")
def world_seed(
    target_ref: str = typer.Argument(
        ...,
        metavar="WORLD_OR_PACK",
        help="a world (id or name), or the pack directory it was made from",
    ),
    seed: int = typer.Option(42, "--seed", help="RNG seed for History"),
    world: str = typer.Option(
        None,
        "--world",
        help="with a pack: the world to seed (id or name; default: the pack's name)",
    ),
) -> None:
    """Run History seeding on a world: layer a seed-dependent past (power groups, their leaders
    and conflicts, in the manifest's \\[history.vocabulary]) on top of the authored geography
    (docs/09). A world keeps the manifest it was made from (D-104), so naming the world is enough;
    a world made before that takes its pack directory. Same manifest + a different seed → a
    different history on identical geography."""

    async def _run() -> None:
        from pathlib import Path

        from uro_core.errors import PackError
        from uro_core.worldpack.create import seed_world
        from uro_core.worldpack.parse import parse_pack

        store = build_store()
        try:
            pack = parse_pack(target_ref) if (Path(target_ref) / "world.toml").is_file() else None
            await connect_store(store)
            name = world or (pack.manifest.name if pack is not None else target_ref)
            target = await _world_or_exit(store, name)
            result = await seed_world(store, target, pack, seed)
        except PackError as exc:
            typer.echo(f"error: {exc}", err=True)
            raise typer.Exit(1) from exc
        finally:
            await store.close()
        typer.echo(f"seeded {target.name!r} with seed {seed} → commit {result.commit_id}")
        typer.echo(
            f"  {result.groups} power groups, {result.wars} conflicts "
            "(on the pack's authored geography)"
        )

    _run_async(_run)


@world_app.command("backfill")
def world_backfill(
    path: str,
    provider: str = typer.Option("openai", help="stub | local | openai | anthropic"),
    model: str = typer.Option(None, help="model id for the worldsmith role"),
    only: str = typer.Option(
        None, "--only", help="comma-separated steps to run, e.g. `names` (default: every gap)"
    ),
) -> None:
    """Offer to fill a thin pack's gaps with AI-generated, provenance-tagged seeds (docs/09), and
    to name any place, group or person seeded with an empty name (D-129).
    Opt-in; prints what WOULD be added (does not rewrite the pack)."""

    async def _run() -> None:
        from uro_core.errors import PackError
        from uro_core.worldpack.backfill import STEPS, backfill_gaps, unnamed
        from uro_core.worldpack.parse import parse_pack
        from uro_core.worldpack.sufficiency import check_sufficiency

        steps = None if only is None else frozenset(p.strip() for p in only.split(",") if p.strip())
        if steps is not None and (not steps or not steps <= set(STEPS)):
            typer.echo(f"error: --only takes any of {', '.join(STEPS)}", err=True)
            raise typer.Exit(1)
        try:
            pack = parse_pack(path)
        except PackError as exc:
            typer.echo(f"error: {exc}", err=True)
            raise typer.Exit(1) from exc
        # graded as the import (and POST /worlds/backfill) grade it: this instance's extraction
        # policy, when the database answers (D-108 review)
        makes_people = await _play_creates_actors()
        before = check_sufficiency(pack, play_creates_actors=makes_people)
        if before.grade == "runnable" and pack.characters and not unnamed(pack):
            typer.echo("pack is already runnable — nothing to backfill")
            return
        async with _metered(build_router(provider, model)) as router:
            augmented, added = await backfill_gaps(
                pack, router, report=before, play_creates_actors=makes_people, only=steps
            )
        after = check_sufficiency(augmented, play_creates_actors=makes_people)
        typer.echo(f"backfill: {before.grade} → {after.grade}")
        for a in added:
            typer.echo(f"  + {a}")
        if not added:
            typer.echo("  (model produced nothing usable — gaps remain)")

    _run_async(_run)


@world_app.command("probe")
def world_probe(
    path: str,
    provider: str = typer.Option("openai", help="stub | local | openai | anthropic"),
    model: str = typer.Option(None, help="model id for the bound roles"),
    tries: int = typer.Option(3, help="structured-output attempts"),
) -> None:
    """Probe whether the bound models can deliver what the world declares (docs/04) — a
    compatibility report, not enforcement."""

    async def _run() -> None:
        from uro_core.engines.probe import run_probes
        from uro_core.errors import PackError
        from uro_core.worldpack.parse import parse_pack

        try:
            pack = parse_pack(path)
        except PackError as exc:
            typer.echo(f"error: {exc}", err=True)
            raise typer.Exit(1) from exc
        async with _metered(build_router(provider, model)) as router:
            report = await run_probes(pack.manifest, router, tries=tries)
        typer.echo(f"probe report for {report.world}: {'OK' if report.ok else 'ISSUES'}")
        for r in report.results:
            gate = f"  (gates {r.gate_for})" if r.gate_for else ""
            typer.echo(f"  [{r.status.upper():4}] {r.name}: {r.detail}{gate}")

    _run_async(_run)


@world_app.command("export")
def world_export(
    world: str,
    out: str = typer.Option(..., "-o", "--out", help="output bundle path (e.g. ashfall.uwp)"),
) -> None:
    """Export a world's whole log to a portable, hash-chain-verified bundle (docs/08)."""

    async def _run() -> None:
        from pathlib import Path

        store = build_store()
        await connect_store(store)
        try:
            w = await _world_or_exit(store, world)
            bundle = await store.export_world(w.world_id)
        finally:
            await store.close()
        Path(out).write_text(bundle.model_dump_json(indent=2))
        typer.echo(f"exported {w.name!r}: {len(bundle.commits)} commits → {out}")

    _run_async(_run)


@world_app.command("verify")
def world_verify(world: str) -> None:
    """Recompute a world's commit hashes from its stored events, and say which don't match. The
    chain has no key: it shows corruption and careless edits, not a forger. Exits 1 if any don't."""

    async def _run() -> None:
        store = build_store()
        await connect_store(store)
        try:
            w = await _world_or_exit(store, world)
            check = await store.verify_world(w.world_id)
        finally:
            await store.close()
        typer.echo(f"{w.name!r}: {check.verified} commit(s) verified")
        if check.unverifiable:
            typer.echo(f"{check.unverifiable} made before hashes could be checked: not judged")
        if check.altered:
            typer.echo(f"error: {len(check.altered)} altered: {', '.join(check.altered)}", err=True)
            raise typer.Exit(1)

    _run_async(_run)


@world_app.command("import")
def world_import(path: str) -> None:
    """Import a world bundle (docs/08): verify its hash chain, then instantiate it as a fresh
    world. A tampered bundle is rejected before anything is written."""

    async def _run() -> None:
        from pathlib import Path

        from uro_core.errors import ExportError
        from uro_core.export import WorldBundle

        bundle = WorldBundle.model_validate_json(Path(path).read_text())
        store = build_store()
        await connect_store(store)
        try:
            world = await store.import_world(bundle)
        except ExportError as exc:
            typer.echo(f"error: bundle failed verification — {exc}", err=True)
            raise typer.Exit(1) from exc
        finally:
            await store.close()
        typer.echo(f"imported {world.name!r} (chain verified) → world {world.world_id}")
        typer.echo(f"continue it:  uro campaign new {world.name} --branch main")

    _run_async(_run)


@app.command()
def play(
    campaign_id: str,
    provider: str = typer.Option("stub", help="stub | local | openai | anthropic"),
    model: str = typer.Option(None, help="model id for local/openai/anthropic providers"),
    bare: bool = typer.Option(
        False,
        help="ablation (T1): raw-transcript GM, no state/recall/extraction. Use a FRESH "
        "campaign — mixing bare and full beats on one corrupts the A/B comparison.",
    ),
    no_mechanics: bool = typer.Option(
        False,
        "--no-mechanics",
        help="narrative-only: full recall + extraction + memory, but NO ruleset/planner "
        "(the thesis test — recall without the mechanics confound). Distinct from --bare.",
    ),
    role_model: list[str] = typer.Option(  # noqa: B008 (typer DI-style default, like every option here)
        None,
        "--role-model",
        help="per-role model override, repeatable: role=spec (spec = 'openai:gpt-4o' or a bare "
        "'gpt-4o' on the default provider). Wins over uro.toml. E.g. --role-model planner=gpt-4o "
        "keeps a cheap default for extraction but a strong planner (docs/04).",
    ),
) -> None:
    """Interactive play loop. Type an action; '/quit' to leave. State persists to Postgres."""
    role_models = parse_role_models(role_model)

    async def _run() -> None:
        store = build_store()
        await connect_store(store)
        try:
            campaign = await store.get_campaign(campaign_id)
            if campaign is None:
                typer.echo(f"no such campaign: {campaign_id}", err=True)
                raise typer.Exit(1)
            # No ruleset in bare (ablation) OR --no-mechanics (narrative-only) mode — the
            # planner/gate are exactly what bare ablates and what no-mechanics skips.
            # Rebind the campaign's OWN ruleset (D-30) — a PbtA campaign plays under uro_pbta.
            own = await registry.resolve_for_campaign(store, campaign)
            engine = Engine(
                store,
                build_router(provider, model, role_models),
                ruleset=None if (bare or no_mechanics) else own,
                bare=bare,
                # without mechanics the story still records how its people size up, in the
                # campaign's own game's words (D-116), for a later session that rolls
                threat=threat_scale(own) if no_mechanics else None,
            )

            history = await store.recent_beats(campaign.branch_id, 3)
            if history:
                typer.echo("— resuming; recent beats —")
                for beat in history:
                    typer.echo(f"  > {beat.intent_text}")
                    typer.echo(f"    {beat.narration}")
                typer.echo("—")
            day: int | None = await store.current_world_time(campaign.branch_id)

            while True:
                try:
                    intent = input("> ").strip()
                except (EOFError, KeyboardInterrupt):
                    typer.echo("")
                    break
                if intent in ("/quit", "/exit"):
                    break
                if not intent:
                    continue
                if intent.startswith("/choose "):  # D-113: /choose <id> <json answer>
                    from uro_core.characters import ChoiceError, answer_character_choice

                    cid, _, raw = intent[8:].strip().partition(" ")
                    try:
                        view = await answer_character_choice(
                            store,
                            campaign,
                            PARTICIPANT,
                            cid,
                            json.loads(raw) if raw else {},
                            on_days=engine.rest,
                        )
                        left = ", ".join(c.id for c in view.choices) or "none"
                        typer.echo(f"  · answered {cid}; choices left: {left}")
                    except (ValueError, CharSpecError, ChoiceError, KeyError) as exc:
                        _echo_refused(exc)
                    continue
                choice = parse_act(intent)  # D-112: `/act <kind> [target]` on a fight turn
                if intent.startswith("/act") and choice is None:
                    typer.echo("usage: /act <action> [target]", err=True)
                    continue
                try:
                    results: list[BeatResult] = []
                    said = intent[4:].strip() if choice is not None else intent
                    turn = TurnChoice.model_validate(choice) if choice else None
                    stream = rules_first(
                        partial(_beat, engine, campaign, said, turn, results.append)
                    )
                    async for chunk in stream:
                        if isinstance(chunk, BeatMechanics):  # before the story (D-100, D-148)
                            checks = [c.model_dump() for c in chunk.outcomes]
                            for line in mechanics_lines({"checks": checks, "mode": chunk.mode}):
                                typer.echo(line)
                            continue
                        sys.stdout.write(chunk)
                        sys.stdout.flush()
                    sys.stdout.write("\n")
                    for line in beat_detail_lines(
                        _details(results[0]) if results else {}, day, mechanics_shown=True
                    ):
                        typer.echo(line)
                    if results:
                        day = results[0].world_day
                except ChoiceRefused as exc:
                    sys.stdout.write("\n")
                    for line in refusal_lines(
                        str(exc), [a.model_dump() for a in exc.legal_actions]
                    ):
                        typer.echo(line, err=True)
                except Exception as exc:
                    sys.stdout.write("\n")
                    typer.echo(f"beat failed ({exc}); nothing was saved — try again.", err=True)
        finally:
            await store.close()

    _run_async(_run)


def _details(result: BeatResult) -> dict[str, Any]:
    """A local beat's details in the shape `beat_committed` carries them (D-98)."""
    return {
        "checks": [c.model_dump() for c in result.outcomes],
        "suggestions": result.suggestions,
        "mode": result.mode,
        "world_day": result.world_day,
        "created": [c.model_dump() for c in result.created],
        "threads_changed": [t.model_dump() for t in result.threads_changed],
        "encounter": result.encounter.model_dump() if result.encounter is not None else None,
        "choices": [c.model_dump() for c in result.choices],
    }


def _beat(
    engine: Engine,
    campaign: Campaign,
    text: str,
    turn: TurnChoice | None,
    on_result: Callable[[BeatResult], None],
    told: Callable[[BeatMechanics], None],
) -> AsyncIterator[str]:
    return engine.run_beat_stream(
        campaign, PARTICIPANT, text, on_result=on_result, on_mechanics=told, action=turn
    )


def parse_act(line: str) -> dict[str, Any] | None:
    """`/act <kind> [target]` as an encounter action (D-112), or None when it isn't one."""
    parts = line.split()
    if len(parts) < 2 or parts[0] != "/act":
        return None
    return {"kind": parts[1], "target_id": parts[2] if len(parts) > 2 else None}


def refusal_lines(reason: str, legal: list[dict[str, Any]]) -> list[str]:
    """A refused fight-turn action and what may be done instead (D-112)."""
    lines = [f"  ! {reason}"]
    for a in legal:
        targets = f" <{'|'.join(a.get('targets') or [])}>" if a.get("targets") else ""
        lines.append(f"    /act {a['kind']}{targets}")
    return lines


def mechanics_lines(details: dict[str, Any]) -> list[str]:
    """Each check's outcome and a fight — what the rules decided (shown before the narration
    when the server sends `beat_checks`, D-100)."""
    lines = [f"  · {c['affordance']}: {c['outcome']}" for c in details.get("checks") or []]
    if details.get("mode") == "encounter":
        lines.append("  · a fight was resolved")
    return lines


def beat_detail_lines(
    details: dict[str, Any],
    previous_day: int | None,
    *,
    mine: bool = True,
    mechanics_shown: bool = False,
) -> list[str]:
    """What `uro play` and `uro connect` show under a beat (D-98): each check's outcome, a
    fight, the day (when it moved, or first seen), what the beat made, and — under the player's
    OWN beat only — the planner's suggestions (in a party they belong to whoever acted)."""
    lines = [] if mechanics_shown else mechanics_lines(details)
    day = details.get("world_day")
    if day is not None and day != previous_day:
        lines.append(f"  · day {day}")
    for t in details.get("threads_changed") or []:  # D-103: any plot whose state moved
        moved = f"{t['from_state']} → {t['to_state']}" if t["from_state"] else t["to_state"]
        lines.append(f"  ~ plot {moved}: {t['stakes']}")
    if mine:  # D-113: choices the ruleset left on the player's own character
        for c in details.get("choices") or []:
            if c.get("standing"):  # D-120: always there, so not news after every beat
                continue
            lines.append(f"  ? {c['id']}: {c['prompt']} — `uro character choose` or /choose")
    wait = details.get("encounter")  # D-112: the fight waits on a player's choice
    if wait:
        who = f" (player {wait['participant_id']})" if wait.get("participant_id") else ""
        lines.append(f"  · the fight waits on {wait['actor_id']}{who}:")
        lines += refusal_lines("", wait.get("legal_actions") or [])[1:]
    created = details.get("created") or []
    if created:
        lines.append("  + new: " + ", ".join(f"{c['name']} ({c['kind']})" for c in created))
    suggestions = details.get("suggestions") or []
    if suggestions and mine:
        lines.append("  ? you could: " + "; ".join(suggestions))
    return lines


@app.command()
def serve(
    host: str = typer.Option("127.0.0.1", help="bind address"),
    port: int = typer.Option(8000, help="bind port"),
    token: list[str] = typer.Option(  # noqa: B008 (typer DI-style default, like every option here)
        None,
        "--token",
        envvar="URO_TOKENS",  # (space-separated) argv is readable by anyone on the machine
        help="bearer token → participant (repeatable). `TOK=participant` names it explicitly (e.g. "
        "--token tok-a=alice); a bare `TOK` maps positionally to player-1..N (docs/08, gap G-16)",
    ),
    admin_token: list[str] = typer.Option(  # noqa: B008
        None,
        "--admin-token",
        envvar="URO_ADMIN_TOKENS",
        help="OPERATOR token TOK[=name] (repeatable, D-39): may seat/mint/revoke for ANOTHER "
        "participant (e.g. a GM seating a party). A plain --token peer may act only for itself.",
    ),
    provider: str = typer.Option("stub", help="stub | local | openai | anthropic"),
    model: str = typer.Option(None, help="model id for the provider"),
    ruleset: str = typer.Option(
        "",
        help="the default ruleset, for campaigns that pin none (default uro-basic); every pinned "
        "campaign plays under its own",
    ),
    arbiter_kind: str = typer.Option(
        None,
        "--arbiter",
        help="turn shape (D-38): party (round-robin) | proposal (propose-then-act) | vote "
        "(consensus). UNSET = auto (solo for 1 token, party for >1). Setting it EXPLICITLY binds "
        "that shape even for a 1-token launch, so a runtime-added player still gets turns (D-39).",
    ),
    nats_url: str = typer.Option(
        None,
        "--nats",
        help="push every commit — from any process — to WebSocket clients live, via the NATS "
        "subjects `uro outbox relay` publishes to (D-67)",
    ),
    subject_prefix: str = typer.Option("uro", "--subject-prefix", help="the relay's prefix"),
    cors_origin: list[str] = typer.Option(  # noqa: B008
        None,
        "--cors-origin",
        help="allow a browser origin to call this server, e.g. --cors-origin http://localhost:5173 "
        "(repeatable). REQUIRED for a web console (a cross-origin SPA); the browser "
        "blocks calls with no CORS header. Pass '*' to allow any origin (dev only; disables "
        "credentials). Omit for CLI/embedded use.",
    ),
) -> None:
    """Run the Uro server (docs/08): a thin FastAPI shell over the engine. Each --token maps to
    a participant; with no --token and no --admin-token, a single 'local' token binds player-1 (the
    solo dev loop, on 127.0.0.1 only: binding any other host needs --token).

    Each campaign plays under the ruleset it pinned, as with `uro play`: one server hosts d20,
    PbtA and Uro Pool campaigns side by side. `--ruleset` sets the default for unpinned ones."""
    import uvicorn
    from uro_core.pipeline.engine import Engine
    from uro_core.session import PartyArbiter, ProposalWindowArbiter, TurnArbiter, VoteArbiter
    from uro_server.app import create_app, engine_deps

    # The default 'local' token is a guessable name, fine on loopback (the solo dev loop) and
    # nowhere else: anyone who can reach a public bind could play as player-1 with it (D-94 review).
    if not token and not admin_token and host not in ("127.0.0.1", "localhost", "::1"):
        typer.echo(
            f"error: binding {host} needs --token or --admin-token: the default 'local' token is "
            "only for 127.0.0.1",
            err=True,
        )
        raise typer.Exit(2)
    # the default 'local' token is for a bare `uro serve` only: with an --admin-token given, adding
    # it would quietly open a second, guessable credential beside the one asked for
    toks = token or ([] if admin_token else ["local"])
    # `TOK=participant` names the participant explicitly (gap G-16 — token order was load-bearing
    # config); a bare `TOK` falls back to positional player-1..N.
    tokens: dict[str, str] = {}
    for i, t in enumerate(toks):
        tok, sep, name = t.partition("=")
        tokens[tok] = name if sep else f"player-{i + 1}"
    # Operator tokens (D-39): resolvable participants like any --token, PLUS flagged admin so they
    # may act for others. A plain --token peer is NOT admin (else any launch peer could impersonate
    # any other — D-39 review). None given → no operator; a new runtime player is seated by an
    # operator or via the direct-DB `uro campaign join`.
    admin_tokens: set[str] = set()
    for j, t in enumerate(admin_token or []):
        tok, sep, name = t.partition("=")
        tokens[tok] = name if sep else f"operator-{j + 1}"
        admin_tokens.add(tok)
    store = build_store()
    # Resolve the ProviderRouter: the DB model-connection registry (D-47) wins if it has usable
    # bindings, else the --provider/uro.toml seed. This first DB touch doubles as the preflight (a
    # down DB → the clean docker-first hint, not a uvicorn startup traceback). A CONFIGURED-but-
    # broken registry (bad KEK, missing key) fails LOUDLY rather than silently serving the stub.
    try:
        router, llm_source = _resolve_router(store, provider, model)
    except (RuntimeError, ValueError) as exc:  # incl. DatabaseUnavailable (a RuntimeError subclass)
        typer.echo(f"error: {exc}", err=True)
        raise typer.Exit(1) from exc
    _require_migrated(store)
    engine = Engine(store, router, ruleset=build_ruleset(ruleset))
    # Pick the turn shape (OQ-7, D-31/D-38/D-39). UNSET (--arbiter not given) is AUTO: solo for one
    # token (the dev loop → SoloArbiter), party for >1. Set EXPLICITLY, the shape binds regardless
    # of launch token count, so a player minted+joined at RUNTIME still gets real turns (D-39)
    # instead of SoloArbiter's always-ADMITTED. Seat each participant's PC via `uro campaign join`.
    shapes: dict[str, type[TurnArbiter]] = {
        "party": PartyArbiter,
        "proposal": ProposalWindowArbiter,
        "vote": VoteArbiter,
    }
    if arbiter_kind is None:
        # a party is several PARTICIPANTS, not several tokens (two tokens for one player is solo)
        arbiter: TurnArbiter | None = PartyArbiter() if len(set(tokens.values())) > 1 else None
    elif arbiter_kind not in shapes:
        raise typer.BadParameter(
            f"--arbiter must be one of {', '.join(shapes)} (got {arbiter_kind!r})"
        )
    else:
        arbiter = shapes[arbiter_kind]()
    deps = engine_deps(store, engine, tokens, admin_tokens, router=router)
    commit_feed = None
    if nats_url:
        from uro_core.adapters.nats import NatsCommitFeed

        commit_feed = NatsCommitFeed(nats_url, subject_prefix=subject_prefix)

    async def _startup() -> None:
        await connect_store(store)
        if deps.hydrate_tokens is not None:  # load durable runtime tokens (D-39) — AFTER connect
            await deps.hydrate_tokens()

    async def _shutdown() -> None:
        await store.close()

    fastapi_app = create_app(
        deps,
        arbiter=arbiter,
        cors_origins=cors_origin or None,
        commit_feed=commit_feed,
        startup=_startup,
        shutdown=_shutdown,
    )

    # (The DB preflight is folded into _resolve_router above — its connect_store gives the same
    # clean docker-first hint on a down DB, and the pool it opens is closed before uvicorn starts;
    # the startup hook re-opens one on uvicorn's own loop.)
    shape = type(arbiter).__name__ if arbiter is not None else "solo"
    typer.echo(
        f"uro server on ws://{host}:{port}  "
        f"({len(tokens)} token(s), provider={provider}, arbiter={shape})"
    )
    typer.echo(f"  LLM: {llm_source}")
    for t, p in tokens.items():
        role = " (operator)" if t in admin_tokens else ""
        typer.echo(f"  token {_mask_token(t)} → {p}{role}")
    if cors_origin:
        typer.echo(f"  CORS: allowing {', '.join(cors_origin)}")
    if nats_url:
        typer.echo(f"  live commits: {nats_url} ({subject_prefix}.>) — run `uro outbox relay` too")
    uvicorn.run(fastapi_app, host=host, port=port, log_level="warning")


def _mask_token(token: str) -> str:
    """A token as the startup lines show it: enough to tell tokens apart, never the secret itself.
    A terminal's scrollback and a process log are read by more people than the token's holder."""
    if len(token) < 12:
        return f"****  ({len(token)} chars)"
    return f"{token[:4]}…{token[-2:]}  ({len(token)} chars)"


@app.command()
def connect(
    campaign_id: str,
    server: str = typer.Option("http://127.0.0.1:8000", help="server base URL"),
    token: str = typer.Option("local", help="bearer token (maps to a participant server-side)"),
) -> None:
    """HTTP-client play mode (docs/08): connect to a running `uro serve` over WebSocket. Type an
    action to take a beat; '/say <text>' for out-of-world table-talk and '/vote <choice>' to vote
    (D-38, both non-canon — they never commit); '/quit' to leave. Beats from every participant on
    the campaign stream in live."""
    import asyncio
    import json
    import uuid

    import websockets

    ws_base = server.replace("http://", "ws://").replace("https://", "wss://").rstrip("/")
    uri = f"{ws_base}/campaigns/{campaign_id}/play?token={token}"

    async def _client() -> None:
        try:
            async with websockets.connect(uri) as ws:
                # A refusal is a close code right after the socket opens (D-107); a seat is
                # announced (participant_joined). Wait a moment for either before saying so.
                first: str | bytes | None = None
                with contextlib.suppress(TimeoutError, websockets.ConnectionClosed):
                    first = await asyncio.wait_for(ws.recv(), timeout=1.5)
                if ws.close_code is not None:
                    _refused(ws.close_code, campaign_id)
                typer.echo(f"connected to {campaign_id} as {token!r}. Type an action; /quit.\n")
                # An intent is SETTLED by one of these, each echoing the intent's text. The prompt
                # waits for it: shown at once, it sat above the streaming narration and was gone by
                # the time the beat committed, so a player retyped an intent and played it twice
                # (live run, 2026-10-31). A server that sends `beat_narrated` (D-71) frees the
                # prompt when the story is told, while the beat is still being extracted; an intent
                # typed then waits on the server until that beat commits.
                settles = {
                    "beat_narrated",  # D-71: the narration is done; the beat commits in the back
                    "beat_committed",
                    "beat_failed",
                    "not_your_turn",
                    "proposal_opened",
                    "intent_rejected",
                    "encounter_action_refused",  # D-112: a fight waits on a different choice
                }
                # intent id → (its text, set when it settles). The server echoes the id as
                # `intent_id`, so another player's identical text never settles ours. Only a server
                # that has never echoed one (an older one) is matched by text; once one has, a frame
                # without an id is another client's.
                pending: dict[str, tuple[str, asyncio.Event]] = {}
                asked: set[str] = set()  # the ids of this client's `choose` frames (D-113)
                echoes = False
                seen_day: int | None = None  # the day the last beat_committed showed
                checked: set[str] = set()  # intents whose beat_checks were already printed

                def settle(msg: dict[str, Any]) -> None:
                    if "intent_id" in msg:
                        hit = pending.pop(str(msg["intent_id"]), None)
                    elif not echoes:
                        text = str(msg.get("intent", msg.get("text", "")))
                        rid = next((k for k, (t, _) in pending.items() if t == text), None)
                        hit = pending.pop(rid) if rid is not None else None
                    else:
                        hit = None
                    if hit is not None:
                        hit[1].set()

                async def frames() -> AsyncIterator[str | bytes]:
                    if first is not None:  # the frame that told us we were seated
                        yield first
                    # a server that goes away ends the session: the prompt loop sees it
                    with contextlib.suppress(websockets.ConnectionClosed):
                        async for raw in ws:
                            yield raw

                async def receive() -> None:
                    nonlocal echoes, seen_day
                    async for raw in frames():
                        msg = json.loads(raw)
                        kind = msg.get("type")
                        echoes = echoes or "intent_id" in msg
                        # one of OUR intents? (decided before settle() pops it)
                        ours = (
                            str(msg["intent_id"]) in pending
                            if "intent_id" in msg
                            else any(t == msg.get("intent") for t, _ in pending.values())
                        )
                        if kind in settles:
                            settle(msg)
                        if kind == "narration_chunk":
                            typer.echo(msg["text"], nl=False)
                        elif kind == "beat_checks":  # what the rules decided, first (D-100)
                            checked.add(str(msg.get("intent_id", msg.get("intent"))))
                            for line in mechanics_lines(msg):
                                typer.echo(line)
                        elif kind == "beat_committed":
                            typer.echo(f"\n  ✓ [{msg['participant_id']}] {msg['intent']!r}")
                            key = str(msg.get("intent_id", msg.get("intent")))
                            shown = key in checked
                            checked.discard(key)
                            for line in beat_detail_lines(
                                msg, seen_day, mine=ours, mechanics_shown=shown
                            ):
                                typer.echo(line)
                            seen_day = msg.get("world_day", seen_day)
                            typer.echo("")
                        elif kind == "not_your_turn":
                            typer.echo("  · not your turn — another player holds it (round-robin)")
                        elif kind == "proposal_opened":
                            typer.echo(
                                f"  · [{msg['participant_id']}] proposes: {msg['text']!r} "
                                "— the turn-holder can enact it"
                            )
                        elif kind == "table_talk":
                            typer.echo(f"  · [{msg['participant_id']}] says: {msg['text']}")
                        elif kind == "vote_tally":
                            typer.echo(
                                f"  · [{msg['participant_id']}] voted {msg['choice']!r} "
                                f"— tally {msg['tally']}"
                            )
                        elif kind == "vote_decided":
                            typer.echo(
                                f"  ✓ vote decided: {msg['choice']!r} — enact it on your turn"
                            )
                        elif kind == "vote_unsupported":
                            typer.echo(
                                "  · voting isn't enabled here (server needs --arbiter vote)"
                            )
                        elif kind == "beat_narrated":
                            typer.echo("")  # end the story's line before the prompt comes back
                        elif kind == "beat_failed":
                            typer.echo(
                                f"\n  ✗ beat failed ({msg.get('intent', '')!r}): {msg['error']}"
                            )
                        elif kind == "choice_answered" and str(msg.get("intent_id")) in asked:
                            left = ", ".join(c["id"] for c in msg.get("choices") or []) or "none"
                            typer.echo(f"  · answered {msg.get('choice_id')}; choices left: {left}")
                        elif kind == "choice_refused" and str(msg.get("intent_id")) in asked:
                            typer.echo(f"  ! {msg.get('reason')}")
                        elif kind == "encounter_action_refused" and ours:
                            # every seat hears it; only the player who acted is shown it (review)
                            for line in refusal_lines(
                                msg["reason"], msg.get("legal_actions") or []
                            ):
                                typer.echo(line)
                            if msg.get("waiting_on"):  # D-114: it is another character's move
                                typer.echo(f"    (the fight waits on {msg['waiting_on']})")
                        elif kind == "encounter_abandoned":  # D-114: the game closed the fight
                            typer.echo("  · the fight was closed, undecided")
                        elif kind == "intent_rejected":
                            typer.echo(
                                f"  ✗ [{msg['participant_id']}] intent rejected: {msg['text']!r}"
                                + (f" ({msg['reason']})" if msg.get("reason") else "")
                            )
                        elif kind == "error":  # D-140: a frame of ours the server couldn't take
                            typer.echo(f"  ✗ {msg['reason']}")
                        elif kind == "commit":  # made elsewhere: another server, the CLI (D-67)
                            for beat in msg.get("beats") or []:
                                typer.echo(f"\n[{beat['participant_id']}] {beat['narration']}")
                            if not msg.get("beats"):
                                typer.echo("\n  · the world changed (no new narration)")
                        elif kind in ("participant_joined", "participant_left"):
                            typer.echo(f"  · {msg['participant_id']} {kind.split('_')[1]}")

                receiver = asyncio.create_task(receive())
                loop = asyncio.get_event_loop()
                # A server that closes the socket while the player is at the prompt (a revoked
                # token, a removed campaign) ends the session here, then says why (D-107 review).
                try:
                    while True:
                        intent = (await loop.run_in_executor(None, input, "> ")).strip()
                        if receiver.done():  # closed while the player typed
                            break
                        if intent in ("/quit", "/exit"):
                            break
                        if intent.startswith("/choose "):  # D-113: /choose <id> <json answer>
                            cid, _, raw = intent[8:].strip().partition(" ")
                            try:
                                ans = json.loads(raw) if raw.strip() else {}
                            except ValueError:
                                typer.echo("usage: /choose <choice_id> <json answer>")
                                continue
                            cid_req = uuid.uuid4().hex
                            asked.add(cid_req)
                            await ws.send(
                                json.dumps(
                                    {
                                        "type": "choose",
                                        "choice_id": cid,
                                        "answer": ans,
                                        "id": cid_req,
                                    }
                                )
                            )
                            continue
                        if intent.startswith("/say "):  # non-canon table-talk (D-38)
                            await ws.send(json.dumps({"type": "table_talk", "text": intent[5:]}))
                        elif intent.startswith("/vote "):  # non-canon consensus vote (D-38)
                            await ws.send(json.dumps({"type": "vote", "choice": intent[6:]}))
                        elif intent:
                            rid = uuid.uuid4().hex
                            settled = asyncio.Event()
                            act = parse_act(intent)  # D-112: `/act <kind> [target]`, a fight turn
                            if act is None and intent.split()[0] == "/act":
                                typer.echo("usage: /act <action> [target]")
                                continue
                            text = intent[4:].strip() if act is not None else intent
                            pending[rid] = (text, settled)
                            frame: dict[str, Any] = {"type": "intent", "text": text, "id": rid}
                            if act is not None:
                                frame["action"] = act
                            await ws.send(json.dumps(frame))
                            waiting = asyncio.ensure_future(settled.wait())
                            # a slow beat (a reasoning model's extraction) still settles well
                            # inside this; past it, or if the server goes away, the prompt returns
                            await asyncio.wait(
                                {waiting, receiver},
                                timeout=600,
                                return_when=asyncio.FIRST_COMPLETED,
                            )
                            waiting.cancel()
                            pending.pop(rid, None)
                            if receiver.done():  # the server closed the connection
                                break
                except websockets.ConnectionClosed:
                    pass
                receiver.cancel()
            if ws.close_code in _REFUSALS:  # refused after a while (a token revoked mid-session)
                _refused(ws.close_code, campaign_id)
        except websockets.InvalidStatus as exc:  # a server older than D-107 refuses the handshake
            typer.echo(f"refused by {server}: {exc}", err=True)
            raise typer.Exit(1) from exc
        except OSError as exc:
            typer.echo(f"could not connect to {server}: {exc} (is `uro serve` running?)", err=True)
            raise typer.Exit(1) from exc

    asyncio.run(_client())


_REFUSALS = {
    4401: "the server doesn't know this token",
    4403: "this token has no character in this campaign (join it first, or use an operator's)",
    4404: "no such campaign on this server",
}


def _refused(code: int, campaign_id: str) -> None:
    """Say why the server closed the play socket (D-107), and exit 1."""
    why = _REFUSALS.get(code, "the server closed the connection")
    typer.echo(f"refused ({campaign_id}): {why} [{code}]", err=True)
    raise typer.Exit(1)


def _server_post(server: str, path: str, token: str, body: dict[str, Any] | None) -> dict[str, Any]:
    """POST JSON (or GET, when `body` is None) to a running `uro serve` — stdlib urllib, no extra
    dep — authed by ?token."""
    import urllib.error
    import urllib.parse
    import urllib.request

    url = f"{server.rstrip('/')}{path}?token={urllib.parse.quote(token)}"
    if body is None:
        req = urllib.request.Request(url)
    else:
        req = urllib.request.Request(
            url, data=json.dumps(body).encode(), headers={"content-type": "application/json"}
        )
    try:
        with urllib.request.urlopen(req) as resp:
            return dict(json.loads(resp.read()))
    except urllib.error.HTTPError as exc:
        typer.echo(f"server said {exc.code}: {exc.read().decode()[:200]}", err=True)
        raise typer.Exit(1) from exc
    except OSError as exc:
        typer.echo(f"could not reach {server}: {exc} (is `uro serve` running?)", err=True)
        raise typer.Exit(1) from exc


@memory_app.command("reembed")
def memory_reembed(
    world: str = typer.Option(None, "--world", help="one world (id or name); default every world"),
    switched: bool = typer.Option(
        False, "--switched", help="the embedder was changed: re-embed every memory with the new one"
    ),
) -> None:
    """Re-embed beat memories as the player's intent with the narration (D-75). Run it once after
    upgrading past 0.12, and after importing an older bundle: memories embedded the old way are
    recalled worse in an index that mixes both. It embeds with the registry's `embedder` role, so
    run it on the worlds played with that embedder (`--world` to pick them); a memory whose stored
    vector has another dimension is skipped, never mixed in. Idempotent; one embedding per memory,
    metered like any other call.

    `--switched`: run once after binding another embedder (D-164). It re-embeds every memory of
    every world with it, all or nothing, since two models' vectors can't be searched together."""
    if switched and world:
        typer.echo("--switched moves the whole database: leave out --world", err=True)
        raise typer.Exit(2)

    async def _run() -> None:
        store = build_store()
        await connect_store(store)
        try:
            world_id = (await _world_or_exit(store, world)).world_id if world else None
            router = await build_router_from_registry(store)
            if router is None:
                raise ValueError("no model registry: bind an embedder first (`uro provider bind`)")
            router.recorder = store.record_llm_call  # metered like any other call (D-66)

            async def embed(texts: list[str]) -> list[list[float]]:
                return await router.embed("embedder", texts)

            if switched:
                n, skipped = await store.switch_embedder(embed), 0
            else:
                n, skipped = await store.reembed_memories(embed, world_id=world_id)
        finally:
            await store.close()
        typer.echo(f"re-embedded {n} memor{'y' if n == 1 else 'ies'}")
        if skipped:
            typer.echo(
                f"skipped {skipped}: their vectors have another dimension than the registry's "
                "embedder (played with a different one; if you changed it, run --switched)",
                err=True,
            )

    _run_async(_run)


@outbox_app.command("status")
def outbox_status() -> None:
    """How many committed beats are waiting to be published."""

    async def _run() -> None:
        store = build_store()
        await connect_store(store)
        try:
            typer.echo(f"pending: {await store.outbox_pending()}")
        finally:
            await store.close()

    _run_async(_run)


@outbox_app.command("relay")
def outbox_relay(
    nats_url: str = typer.Option(..., "--nats", help="NATS server URL, e.g. nats://localhost:4222"),
    stream: str = typer.Option("URO", help="JetStream stream (created if missing)"),
    subject_prefix: str = typer.Option("uro", help="subjects are <prefix>.<world>.<branch>"),
    once: bool = typer.Option(False, "--once", help="drain what is pending, then exit"),
    interval: float = typer.Option(1.0, help="seconds between polls (without --once)"),
    batch: int = typer.Option(100, min=1, help="commits claimed per transaction"),
) -> None:
    """Publish committed beats to NATS JetStream (D-57). At-least-once from the outbox; JetStream
    drops a re-sent commit (Nats-Msg-Id = commit id). Run ONE relay to keep each branch in commit
    order (there is no global order across branches); several are safe — no row is published
    twice — but may interleave a branch. A publish error is retried with backoff (`--once` exits
    instead)."""
    try:
        from uro_core.adapters.nats import NatsJetStreamPublisher
    except ImportError as exc:
        typer.echo("the NATS relay needs `pip install 'uro-core[nats]'`", err=True)
        raise typer.Exit(1) from exc
    from uro_core.outbox import relay_forever, relay_outbox

    async def _run() -> None:
        store = build_store()
        await connect_store(store)
        publisher = NatsJetStreamPublisher(nats_url, stream=stream, subject_prefix=subject_prefix)
        await publisher.connect()
        try:
            if once:  # a one-shot drain: an error exits non-zero (right for scripts and cron)
                sent = await relay_outbox(store, publisher, limit=batch)
                typer.echo(f"published {sent} commit(s)")
                return
            # the daemon: a publish error is logged and retried with backoff, never fatal
            await relay_forever(
                store,
                publisher,
                interval=interval,
                limit=batch,
                on_published=lambda n: typer.echo(f"published {n} commit(s)"),
            )
        finally:
            await publisher.close()
            await store.close()

    _run_async(_run)


@token_app.command("mint")
def token_mint(
    campaign_id: str,
    participant: str = typer.Option(
        ..., help="participant to mint for (yourself, or anyone with an operator token)"
    ),
    server: str = typer.Option("http://127.0.0.1:8000", help="server base URL"),
    token: str = typer.Option(..., help="your bearer token (self-service) or an operator --token"),
) -> None:
    """Mint a durable session token for an already-seated participant (docs/18 B10, D-39). Self-or-
    operator scoped; the participant must have a PC on the campaign (`uro campaign join` first)."""
    out = _server_post(
        server, f"/campaigns/{campaign_id}/tokens", token, {"participant": participant}
    )
    typer.echo(out.get("token", out))


@token_app.command("revoke")
def token_revoke(
    campaign_id: str,
    target: str = typer.Option(None, "--target", help="the token to revoke"),
    participant: str = typer.Option(
        None, "--participant", help="revoke every live token this participant holds here"
    ),
    server: str = typer.Option("http://127.0.0.1:8000", help="server base URL"),
    token: str = typer.Option(..., help="your bearer token (own token) or an operator --token"),
) -> None:
    """Revoke a session token (docs/18 B10, D-39), or with --participant all of a participant's —
    so an operator can remove a player without holding their token. Self-or-operator scoped.
    Blocks a new connect, and a live socket is closed at its next message."""
    if (target is None) == (participant is None):
        typer.echo("give exactly one of --target <token> or --participant <id>", err=True)
        raise typer.Exit(1)
    body = {"token": target} if target is not None else {"participant": participant}
    out = _server_post(server, f"/campaigns/{campaign_id}/tokens/revoke", token, body)
    if participant is not None:
        typer.echo(f"revoked {out.get('count', 0)} token(s) for {participant}")
    else:
        typer.echo("revoked" if out.get("revoked") else "no live token matched (already revoked?)")


@token_app.command("list")
def token_list(
    campaign_id: str,
    server: str = typer.Option("http://127.0.0.1:8000", help="server base URL"),
    token: str = typer.Option(..., help="an operator --token (all) or your own token (yours)"),
) -> None:
    """A campaign's runtime tokens — who holds one, when it was minted, whether it's revoked. Never
    the token itself; `token_id` is a hash prefix."""
    out = _server_post(server, f"/campaigns/{campaign_id}/tokens", token, None)
    tokens = out.get("tokens", [])
    if not tokens:
        typer.echo("(no runtime tokens)")
    for t in tokens:
        state = "revoked" if t["revoked"] else "live"
        typer.echo(f"{t['token_id']}  {t['participant_id']:<16} {state:<8} {t['created_at']}")


@branch_app.command("list")
def branch_list(world: str) -> None:
    """List a world's branches (with head depth) and its markers."""

    async def _run() -> None:
        store = build_store()
        await connect_store(store)
        try:
            w = await _world_or_exit(store, world)
            branches = await store.list_branches(w.world_id)
            days = await store.current_world_time_batch([b.branch_id for b in branches])
            markers = await store.list_markers(w.world_id)
        finally:
            await store.close()
        typer.echo(f"world: {w.world_id}  ({w.name})")
        typer.echo("branches:")
        for b in branches:
            forked = f"  forked@{b.forked_from}" if b.forked_from else ""
            head = b.head_commit if b.head_commit else "-"
            day = days.get(b.branch_id, 0)
            typer.echo(f"  {b.name:<16} head={head} depth={b.head_depth} day={day}{forked}")
        if markers:
            typer.echo("markers:")
            for m in markers:
                typer.echo(f"  {m.name:<16} → {m.commit_id}")

    _run_async(_run)


@branch_app.command("fork")
def branch_fork(
    world: str,
    at: str = typer.Option(..., "--at", help="marker name or commit id to fork from"),
    name: str = typer.Option(..., "--name", help="name for the new branch"),
    time_skip_days: int = typer.Option(
        0, "--time-skip-days", help="advance in-fiction time on the fork (e.g. 365 = a year later)"
    ),
) -> None:
    """Fork a new branch from any commit or marker (docs/03: branch anywhere)."""

    async def _run() -> None:
        store = build_store()
        await connect_store(store)
        try:
            w = await _world_or_exit(store, world)
            branch = await store.fork_branch(w.world_id, at, name)
            if time_skip_days > 0:
                # agenda_tick time-skips AND fires the world's downtime agenda rules (docs/17); it
                # needs no LLM, so a stub router suffices. A rule-less world → a plain time-skip.
                pick = registry.resolve_for_branch(store, branch.branch_id)
                ruleset = await _time_skip_ruleset(pick)
                engine = Engine(store, build_router("stub", None), ruleset=ruleset)
                await engine.agenda_tick(branch.branch_id, time_skip_days, reason=FORK_TIME_SKIP)
        finally:
            await store.close()
        forked = branch.forked_from if branch.forked_from else "-"
        typer.echo(f"forked branch {name!r}: {branch.branch_id}")
        typer.echo(f"  from {forked}  (head = {forked})")
        if time_skip_days > 0:
            typer.echo(f"  time-skipped {time_skip_days} day(s) on the fork")

    _run_async(_run)


@branch_app.command("mark")
def branch_mark(
    world: str,
    name: str,
    branch: str = typer.Option("main", "--branch", help="branch whose head to mark"),
) -> None:
    """Mark a branch's current head with a name (a fork root, docs/03)."""

    async def _run() -> None:
        store = build_store()
        await connect_store(store)
        try:
            w = await _world_or_exit(store, world)
            b = await store.get_branch_by_name(w.world_id, branch)
            if b is None:
                typer.echo(f"no such branch: {branch}", err=True)
                raise typer.Exit(1)
            marker = await store.create_marker(w.world_id, name, b.branch_id)
        finally:
            await store.close()
        typer.echo(f"marker {marker.name!r} → commit {marker.commit_id} on branch {branch!r}")

    _run_async(_run)


@app.command()
def log(
    world: str,
    branch: str = typer.Option("main", "--branch", help="branch to view (default main)"),
    limit: int = typer.Option(20, "--limit", help="max commits to show"),
) -> None:
    """Commit lineage for a branch, git-log style (docs/08). Per-branch — never a merge."""

    async def _run() -> None:
        store = build_store()
        await connect_store(store)
        try:
            w = await _world_or_exit(store, world)
            b = await store.get_branch_by_name(w.world_id, branch)
            if b is None:
                typer.echo(f"no such branch: {branch}", err=True)
                raise typer.Exit(1)
            entries = await store.lineage(b.branch_id, limit)
        finally:
            await store.close()
        typer.echo(f"world {w.name}  branch {branch!r}  (head depth {b.head_depth})")
        for e in entries:
            marks = f"  [{', '.join(e.markers)}]" if e.markers else ""
            typer.echo(f"  {e.depth:>4} {e.commit_id}  {e.summary}{marks}")

    _run_async(_run)


def _row(row: dict[str, Any]) -> str:
    """One projection/event row as a compact JSON line (dates and ids stringified)."""
    return json.dumps(row, default=str, ensure_ascii=False)


async def _branch_or_exit(store: PostgresEventStore, world: World, branch: str) -> Any:
    b = await store.get_branch_by_name(world.world_id, branch)
    if b is None:
        typer.echo(f"no such branch: {branch}", err=True)
        raise typer.Exit(1)
    return b


async def _campaign_or_exit(store: PostgresEventStore, campaign_id: str) -> Any:
    c = await store.get_campaign(campaign_id)
    if c is None:
        typer.echo(f"no such campaign: {campaign_id}", err=True)
        raise typer.Exit(1)
    return c


@world_app.command("list")
def world_list() -> None:
    """List every world — the names `uro log`/`uro branch …`/`uro campaign new` take."""

    async def _run() -> None:
        store = build_store()
        await connect_store(store)
        try:
            worlds = await store.list_worlds()
        finally:
            await store.close()
        if not worlds:
            typer.echo("(no worlds — create one with `uro world new` or `uro world create`)")
        for w in worlds:
            typer.echo(f"{w.world_id}  {w.name}")
            # what the world says about itself (D-104), when it says anything
            about = [
                *([w.description] if w.description else []),
                *([f"tone: {', '.join(w.tone)}"] if w.tone else []),
                *([f"content: {w.content.get('rating')}"] if w.content else []),
            ]
            if about:
                typer.echo(f"    {' · '.join(about)}")

    _run_async(_run)


@app.command()
def events(
    world: str,
    branch: str = typer.Option("main", "--branch", help="branch to read (default main)"),
    event_type: str = typer.Option(None, "--type", help="only this event type"),
    entity: str = typer.Option(None, "--entity", help="only events touching this entity ref"),
    caused_by: str = typer.Option(None, "--caused-by", help="only this cause kind"),
    limit: int = typer.Option(50, "--limit", min=0, help="max events"),
) -> None:
    """The raw event log along a branch, newest first (docs/12) — omniscient: claim truth values,
    hidden beliefs and sheets included (the operator view, D-45)."""

    async def _run() -> None:
        store = build_store()
        await connect_store(store)
        try:
            w = await _world_or_exit(store, world)
            b = await _branch_or_exit(store, w, branch)
            evs = await store.branch_events(
                b.branch_id,
                event_type=event_type,
                entity_ref=entity,
                caused_by=caused_by,
                limit=limit,
            )
        finally:
            await store.close()
        for e in evs:
            refs = f" [{', '.join(e.entity_refs)}]" if e.entity_refs else ""
            typer.echo(f"{e.event_type}{refs}  {_row(e.payload)}")

    _run_async(_run)


@app.command()
def show(
    world: str,
    ref: str = typer.Argument(
        ..., help="a commit id (as `uro log` prints it, or a unique prefix) or a marker"
    ),
) -> None:
    """One commit's ordered events + metadata (the operator view, D-45)."""

    async def _run() -> None:
        store = build_store()
        await connect_store(store)
        try:
            w = await _world_or_exit(store, world)
            commit_id = await store.resolve_ref(w.world_id, ref)
            detail = await store.commit_detail(w.world_id, commit_id)
        finally:
            await store.close()
        if detail is None:
            typer.echo(f"no such commit: {ref}", err=True)
            raise typer.Exit(1)
        parent = detail.parent_id or "(genesis)"
        typer.echo(f"commit {detail.commit_id}  depth {detail.depth}  parent {parent}")
        for e in detail.events:
            refs = f" [{', '.join(e.entity_refs)}]" if e.entity_refs else ""
            typer.echo(f"  {e.seq:>3} {e.event_type}{refs}  {_row(e.payload)}")

    _run_async(_run)


@app.command()
def state(
    campaign_id: str = typer.Argument(None, help="a campaign (or pass --world)"),
    world: str = typer.Option(None, "--world", help="read a world branch or past commit instead"),
    branch: str = typer.Option(None, "--branch", help="with --world: a branch head (default main)"),
    at: str = typer.Option(None, "--at", help="with --world: any commit, marker, or id prefix"),
    sections: str = typer.Option(
        "actors,threads,places,factions",
        "--sections",
        help="comma-separated projections, e.g. actors,claims,beliefs,sheets,items,edges,counters",
    ),
    story: bool = typer.Option(
        False, "--story", help="a campaign's state as its told story has shown it (D-117)"
    ),
) -> None:
    """World state, one JSON row per entity: a campaign's now, or with --world any branch head or
    any past commit (--at materializes it like a fork and discards it — nothing is written). Every
    section, including the omniscient ones (claim truth values, hidden beliefs, sheets): the
    operator view (D-45). --story narrows a campaign's actors, places, factions and threads to
    what its beats have named or made (what a player's client shows)."""

    async def _run() -> None:
        if (campaign_id is None) == (world is None):
            typer.echo("give a campaign id, or --world <world> [--branch B | --at REF]", err=True)
            raise typer.Exit(1)
        if at is not None and branch is not None:
            typer.echo("give --at or --branch, not both", err=True)
            raise typer.Exit(1)
        if campaign_id is not None and (at is not None or branch is not None):
            typer.echo(
                "--at/--branch read a world: use --world (a campaign shows its now)", err=True
            )
            raise typer.Exit(1)
        if story and campaign_id is None:
            typer.echo("--story reads a campaign's story: give a campaign id", err=True)
            raise typer.Exit(1)
        names = [s.strip() for s in sections.split(",") if s.strip()]
        store = build_store()
        await connect_store(store)
        try:
            if campaign_id is not None:
                c = await _campaign_or_exit(store, campaign_id)
                if story:
                    from uro_core.timeline.story import story_state

                    rows = await story_state(store, c.branch_id, names)
                else:
                    rows = (await store.query_across([c.branch_id], names))[c.branch_id]
            else:
                w = await _world_or_exit(store, world)
                if at is not None:
                    commit_id, rows = await store.state_at(w.world_id, at, names)
                    typer.echo(f"at commit {commit_id}")
                else:
                    b = await _branch_or_exit(store, w, branch or "main")
                    rows = (await store.query_across([b.branch_id], names))[b.branch_id]
        finally:
            await store.close()
        for section, section_rows in rows.items():
            typer.echo(f"{section} ({len(section_rows)}):")
            for r in section_rows:
                typer.echo(f"  {_row(r)}")

    _run_async(_run)


@app.command()
def chronicle(
    campaign_id: str = typer.Argument(None, help="a campaign (or pass --world for any branch)"),
    world: str = typer.Option(None, "--world", help="read a world branch instead of a campaign"),
    branch: str = typer.Option("main", "--branch", help="with --world: the branch (default main)"),
    limit: int = typer.Option(10, "--limit", min=0, help="max beats"),
) -> None:
    """The recent beats of a campaign — or, with --world, of any named branch — oldest first."""

    async def _run() -> None:
        if (campaign_id is None) == (world is None):
            typer.echo("give a campaign id, or --world <world> [--branch]", err=True)
            raise typer.Exit(1)
        store = build_store()
        await connect_store(store)
        try:
            if campaign_id is not None:
                branch_id = (await _campaign_or_exit(store, campaign_id)).branch_id
            else:
                w = await _world_or_exit(store, world)
                branch_id = (await _branch_or_exit(store, w, branch)).branch_id
            records = await store.beat_records(branch_id, limit)
        finally:
            await store.close()
        if not records:
            typer.echo("(no beats yet)")
        for record in records:  # each beat's words, then what its commit said (D-115)
            beat = record.beat
            typer.echo(f"> [{beat.participant_id}] {beat.intent_text}")
            for check in record.checks:
                typer.echo(f"  · {check.affordance}: {check.outcome}")
            if record.mode == "encounter":
                typer.echo("  · a fight")
            if record.created:
                made = ", ".join(f"{c.name} ({c.kind})" for c in record.created)
                typer.echo(f"  + new: {made}")
            for t in record.threads_changed:
                typer.echo(f"  ~ plot {t.from_state or 'new'} → {t.to_state}: {t.stakes}")
            typer.echo(f"{beat.narration}\n")

    _run_async(_run)


async def _call_scope(
    store: PostgresEventStore, world: str | None, campaign: str | None
) -> tuple[str | None, list[str] | None]:
    """--world / --campaign → (world_id, branch_ids); a campaign's calls are its branch's (D-66)."""
    world_id = (await _world_or_exit(store, world)).world_id if world else None
    branch_ids = [(await _campaign_or_exit(store, campaign)).branch_id] if campaign else None
    return world_id, branch_ids


@app.command()
def usage(
    stage: str = typer.Option(None, "--stage", help="only this pipeline stage"),
    world: str = typer.Option(None, "--world", help="only calls that served this world"),
    campaign: str = typer.Option(None, "--campaign", help="only calls on this campaign's branch"),
) -> None:
    """LLM-call telemetry by stage: calls, models, token counts, average latency (D-66)."""

    async def _run() -> None:
        store = build_store()
        await connect_store(store)
        try:
            world_id, branch_ids = await _call_scope(store, world, campaign)
            rows = await store.usage_by_stage(stage, world_id=world_id, branch_ids=branch_ids)
        finally:
            await store.close()
        typer.echo(f"total calls: {sum(int(r['calls']) for r in rows)}")
        for r in rows:
            typer.echo(f"  {_row(r)}")

    _run_async(_run)


@db_app.command("trim-calls")
def db_trim_calls(
    days: int = typer.Option(30, "--days", min=0, help="keep the answers of the last N days"),
) -> None:
    """Drop what models answered in older calls. Each call's token counts stay, so `uro usage`
    still adds up; `uro calls` no longer shows those answers."""

    async def _run() -> None:
        store = build_store()
        await connect_store(store)
        try:
            count = await store.forget_llm_responses(days)
        finally:
            await store.close()
        typer.echo(f"dropped {count} answer(s) older than {days} day(s); their counts are kept")

    _run_async(_run)


@app.command()
def calls(
    stage: str = typer.Option(None, "--stage", help="e.g. extractor, planner"),
    world: str = typer.Option(None, "--world", help="only calls that served this world"),
    campaign: str = typer.Option(None, "--campaign", help="only calls on this campaign's branch"),
    limit: int = typer.Option(5, "--limit", min=1, max=200, help="how many, newest first"),
) -> None:
    """Recent LLM calls with what each structured one returned (D-66) — e.g. the extractor's raw
    JSON for a beat that committed less than its narration said."""

    async def _run() -> None:
        store = build_store()
        await connect_store(store)
        try:
            world_id, branch_ids = await _call_scope(store, world, campaign)
            rows = await store.recent_llm_calls(
                stage=stage, world_id=world_id, branch_ids=branch_ids, limit=limit
            )
        finally:
            await store.close()
        if not rows:
            typer.echo("(no metered calls)")
        for r in rows:
            tokens = f"{r['tokens_in'] or '?'}→{r['tokens_out'] or '?'} tokens"
            typer.echo(
                f"{r['created_at']:%Y-%m-%d %H:%M:%S}  {r['stage_tag']:<10} {r['model'] or '-'}  "
                f"{tokens}  {r['latency_ms']}ms"
                + (f"  FAILED: {r['error']}" if r.get("error") else "")
            )
            if r["response"] is not None:
                typer.echo(f"  {r['response']}")

    _run_async(_run)


@rules_app.command("schema")
def rules_schema() -> None:
    """Print the world-rules grammar as JSON Schema (D-105), with the version this engine writes
    and the versions it reads."""
    from uro_core.worldpack import rules as R

    typer.echo(
        json.dumps(
            {
                "rules_api_version": R.RULES_API_VERSION,
                "supported_versions": sorted(R._SUPPORTED_VERSIONS),
                "rule_pack_schema": R.rule_pack_schema(),
            },
            indent=2,
        )
    )


@rules_app.command("validate")
def rules_validate(path: str) -> None:
    """Check world rules on their own, as creating a world would (D-105): <path> is a pack
    directory (its rules.yaml / agendas.yaml), or a JSON file holding one rule pack
    ({rules_api_version, rules, agendas})."""
    from pathlib import Path

    from uro_core.errors import PackError
    from uro_core.worldpack.parse import _rule_pack
    from uro_core.worldpack.rules import check_rule_pack

    target = Path(path)
    try:
        if target.is_dir():
            pack = _rule_pack(target)
            if pack is None:
                typer.echo(f"error: {path} has no rules.yaml or agendas.yaml", err=True)
                raise typer.Exit(1)
        else:
            pack = check_rule_pack(json.loads(target.read_text()))
    except (PackError, ValueError, OSError) as exc:  # json.JSONDecodeError is a ValueError
        typer.echo(f"error: {exc}", err=True)
        raise typer.Exit(1) from exc
    typer.echo(
        f"ok: {len(pack.rules)} rules, {len(pack.agendas)} agendas "
        f"(rules_api_version {pack.rules_api_version})"
    )


@ruleset_app.command("describe")
def ruleset_describe(
    ruleset_id: str = typer.Argument(..., help="A ruleset id, as `uro ruleset list` shows them."),
    config: Path | None = typer.Option(  # noqa: B008
        None,
        "--config",
        help="The settings to describe it under: a .toml or .json file (what a world's "
        "`[ruleset.config]` or a campaign's settings would hold). Default: its defaults.",
    ),
    as_json: bool = typer.Option(False, "--json", help="Everything, as JSON."),
) -> None:
    """One ruleset as it stands under given settings (D-114): the checks it offers and what a
    character spec may say. For a ruleset whose game is its settings (uro-composable; examples in
    examples/definitions/), this is how to read the game."""
    import tomllib

    from uro_core.characters import ruleset_info

    settings: dict[str, Any] | None = None
    if config is not None:
        try:
            text = config.read_text()
            settings = tomllib.loads(text) if config.suffix == ".toml" else json.loads(text)
        except (OSError, ValueError) as exc:
            typer.echo(f"can't read {config}: {exc}", err=True)
            raise typer.Exit(1) from exc
    try:
        info = ruleset_info(registry.resolve(ruleset_id, "", settings))
    except (KeyError, ValueError) as exc:
        typer.echo(str(exc.args[0]) if exc.args else str(exc), err=True)
        raise typer.Exit(1) from exc
    if as_json:
        typer.echo(json.dumps(info, indent=2))
        return
    typer.echo(f"{info['id']}@{info['version']}")
    spec = info["spec_schema"]
    closed = spec.get("additionalProperties") is False
    keys = ", ".join(spec.get("properties", {})) or ("(nothing to choose)" if closed else "(any)")
    typer.echo(f"  spec: {keys}")
    if not info["affordances"]:
        typer.echo("  no checks: every beat is narration")
    for a in info["affordances"]:
        triggers = f"  [{', '.join(a['trigger_categories'])}]" if a["trigger_categories"] else ""
        fight = "  (starts a fight)" if a["starts_encounter"] else ""
        typer.echo(f"  {a['id']}: {a['description']}{triggers}{fight}")


@ruleset_app.command("list")
def ruleset_list() -> None:
    """The rulesets a world can declare (`\\[ruleset] id` in world.toml): the built-ins and
    installed plugins (D-65), each with the settings a game may give it under
    `\\[ruleset.config]` and their defaults (D-62). A plugin that can't be used is listed with
    the reason."""
    for rid in registry.available():
        try:  # one plugin's fault (e.g. a setting with no default) must not hide the rest
            rs = registry.resolve(rid)
            sheet = ", ".join(rs.sheet_schema().get("properties", {}))
            settings = rs.config_schema().get("properties", {})
            from uro_core.rulesets.base import spec_schema_of

            spec_keys = ", ".join(spec_schema_of(rs).get("properties", {}))
        except Exception as exc:
            typer.echo(f"{rid}  (can't list with default settings: {exc})")
            continue
        typer.echo(f"{rs.id}@{rs.version}  sheet: {sheet}")
        if spec_keys:  # what `--spec` may hold (D-112)
            typer.echo(f"    spec: {spec_keys}")
        for key, spec in settings.items():
            what = spec.get("description", "")
            typer.echo(f"    {key:<24} default {spec.get('default')!s:<5} {what}")
    for rid, why in sorted(registry.broken().items()):  # an installed plugin that can't be used
        typer.echo(f"{rid}  UNUSABLE: {why}")


@campaign_app.command("list")
def campaign_list(
    world: str = typer.Option(None, "--world", help="only this world's campaigns (name or id)"),
) -> None:
    """List campaigns with their world, branch, and ruleset."""

    async def _run() -> None:
        store = build_store()
        await connect_store(store)
        try:
            world_id = (await _world_or_exit(store, world)).world_id if world else None
            campaigns = await store.list_campaigns(world_id)
            worlds = {w.world_id: w.name for w in await store.list_worlds()}
            branches = {}
            for c in campaigns:
                b = await store.get_branch(c.branch_id)
                branches[c.branch_id] = b.name if b else c.branch_id
        finally:
            await store.close()
        if not campaigns:
            typer.echo("(no campaigns)")
        for c in campaigns:
            typer.echo(
                f"{c.campaign_id}  world={worlds.get(c.world_id, c.world_id)}  "
                f"branch={branches[c.branch_id]}  ruleset={c.ruleset_id or '-'}"
            )

    _run_async(_run)


@campaign_app.command("show")
def campaign_show(campaign_id: str) -> None:
    """One campaign: its world, branch, ruleset, seed, in-fiction day, and seated PCs."""

    async def _run() -> None:
        store = build_store()
        await connect_store(store)
        try:
            c = await _campaign_or_exit(store, campaign_id)
            w = await store.get_world(c.world_id)
            b = await store.get_branch(c.branch_id)
            day = await store.current_world_time(c.branch_id)
            seats = []
            for participant in await store.pc_seats(campaign_id):
                pc = await store.pc_for_participant(campaign_id, participant)
                actor = await store.get_actor(c.branch_id, pc) if pc else None
                seats.append((participant, pc, actor.name if actor else "?"))
        finally:
            await store.close()
        typer.echo(f"campaign {c.campaign_id}")
        typer.echo(f"  world    {w.name if w else c.world_id}")
        typer.echo(f"  branch   {b.name if b else c.branch_id}")
        rs = f"{c.ruleset_id}@{c.ruleset_version}" if c.ruleset_id else "-"
        typer.echo(f"  ruleset  {rs}   seed {c.seed}   day {day}")
        typer.echo("  seats:" if seats else "  seats: (none — the campaign has ended)")
        for participant, pc, name in seats:
            typer.echo(f"    {participant} → {pc} ({name})")

    _run_async(_run)


def _print_removed(removed: dict[str, int]) -> None:
    kept = {k: v for k, v in removed.items() if v}
    typer.echo("removed: " + (", ".join(f"{v} {k}" for k, v in kept.items()) or "nothing"))


def _confirm_or_exit(yes: bool, what: str) -> None:
    if not yes:
        typer.echo(
            f"this permanently deletes {what}; nothing can bring it back. Pass --yes.", err=True
        )
        raise typer.Exit(1)


@world_app.command("delete")
def world_delete(
    world: str,
    yes: bool = typer.Option(False, "--yes", help="confirm: the world is gone for good"),
) -> None:
    """Remove a world and everything it holds, for good (D-99): campaigns, branches, history,
    memories, its players' notes for it, and the model calls metered for it. A privacy wipe."""

    async def _run() -> None:
        store = build_store()
        await connect_store(store)
        try:
            w = await _world_or_exit(store, world)
            _confirm_or_exit(yes, f"the world {w.name!r} ({w.world_id})")
            removed = await store.delete_world(w.world_id)
        finally:
            await store.close()
        _print_removed(removed)

    _run_async(_run)


@branch_app.command("delete")
def branch_delete(
    world: str,
    branch: str,
    yes: bool = typer.Option(False, "--yes", help="confirm: the branch is gone for good"),
) -> None:
    """Remove a branch, its campaigns and the commits only it reaches (D-99); history it shares
    with other branches stays. A world's main branch can't be removed (remove the world)."""

    async def _run() -> None:
        store = build_store()
        await connect_store(store)
        try:
            w = await _world_or_exit(store, world)
            b = await _branch_or_exit(store, w, branch)
            _confirm_or_exit(yes, f"the branch {b.name!r} of {w.name!r}")
            try:
                removed = await store.delete_branch(b.branch_id)
            except ValueError as exc:
                typer.echo(f"error: {exc}", err=True)
                raise typer.Exit(1) from exc
        finally:
            await store.close()
        _print_removed(removed)

    _run_async(_run)


@campaign_app.command("delete")
def campaign_delete(
    campaign_id: str,
    yes: bool = typer.Option(False, "--yes", help="confirm: the campaign is gone for good"),
) -> None:
    """Remove a campaign and its branch (D-99). Refused for a campaign on its world's main branch
    (remove the world) or on a branch other campaigns share (remove the branch)."""

    async def _run() -> None:
        from uro_core.timeline.removal import delete_campaign

        store = build_store()
        await connect_store(store)
        try:
            c = await _campaign_or_exit(store, campaign_id)
            _confirm_or_exit(yes, f"the campaign {c.campaign_id} and its branch")
            try:
                removed = await delete_campaign(store, c.campaign_id)
            except ValueError as exc:
                typer.echo(f"error: {exc}", err=True)
                raise typer.Exit(1) from exc
        finally:
            await store.close()
        _print_removed(removed)

    _run_async(_run)


@campaign_app.command("thread-state")
def campaign_thread_state(
    campaign_id: str,
    thread_id: str,
    state: str = typer.Argument(..., help="dormant | offered | active | resolved | dead"),
) -> None:
    """Move a plot through its lifecycle (D-102): one commit, then the world's rules react. Any
    thread, authored or made in play: when a plot opens, sleeps or ends is the game's call."""

    async def _run() -> None:
        store = build_store()
        await connect_store(store)
        try:
            c = await _campaign_or_exit(store, campaign_id)
            # the world's rules need no LLM, so a stub router suffices (like `campaign time-skip`);
            # and no ruleset either: one that can't be built doesn't block moving a plot (review)
            ruleset = await _time_skip_ruleset(registry.resolve_for_campaign(store, c))
            engine = Engine(store, build_router("stub", None), ruleset=ruleset)
            try:
                commit = await engine.set_thread_state(c, thread_id, state)
            except KeyError as exc:
                typer.echo(f"no such thread on this campaign: {thread_id}", err=True)
                raise typer.Exit(1) from exc
            except ValueError as exc:
                typer.echo(f"error: {exc}", err=True)
                raise typer.Exit(1) from exc
        finally:
            await store.close()
        typer.echo(f"thread {thread_id} → {state}  (commit {commit.commit_id})")

    _run_async(_run)


@campaign_app.command("pacing")
def campaign_pacing(campaign_id: str) -> None:
    """Which live plots have gone quiet, and the one the next beat would name to the narrator
    (the pacing director, D-95: off unless the world's `\\[pacing]` turns it on, D-96)."""

    async def _run() -> None:
        from uro_core.pipeline.pacing import pacing_report

        store = build_store()
        await connect_store(store)
        try:
            c = await _campaign_or_exit(store, campaign_id)
            report = await pacing_report(store, c.branch_id)
        finally:
            await store.close()
        st = report.settings
        when = (
            "off (the world's [pacing] quiet_after turns it on)"
            if st.quiet_after == 0
            else f"names a plot quiet {st.quiet_after}+ beats, at most once every {st.every}"
        )
        typer.echo(f"pacing: {when}   (over the last {report.beats_read} beats)")
        if not report.threads:
            typer.echo("  (no live threads)")
        for t in sorted(report.threads, key=lambda t: (-t.quiet_beats, t.thread_id)):
            quiet = f"{t.quiet_beats}{'+' if t.at_least else ''}"
            mark = "  ← next" if t.thread_id == report.next_paced else ""
            life = f"developed {t.developments}, live {t.beats_live}"  # D-102
            typer.echo(f"  {quiet:>4} beats quiet  [{t.thread_id}] {t.stakes}  ({life}){mark}")

    _run_async(_run)


@branch_app.command("diff")
def branch_diff(
    world: str,
    a: str = typer.Argument(..., help="the base branch"),
    b: str = typer.Argument(..., help="the branch to compare against it"),
    sections: str = typer.Option(None, "--sections", help="comma-separated projections"),
) -> None:
    """What differs from branch A to branch B, per projection: + added in B, - removed from A,
    ~ changed (the B-side row). Omniscient (claim truth, beliefs, sheets) — the operator view."""

    async def _run() -> None:
        store = build_store()
        await connect_store(store)
        try:
            w = await _world_or_exit(store, world)
            ba = await _branch_or_exit(store, w, a)
            bb = await _branch_or_exit(store, w, b)
            names = [x.strip() for x in sections.split(",") if x.strip()] if sections else None
            diff = await store.diff_branches(ba.branch_id, bb.branch_id, names)
        finally:
            await store.close()
        changed = False
        for section, parts in diff.items():
            rows = [("+", r) for r in parts["added"]] + [("-", r) for r in parts["removed"]]
            rows += [("~", r) for r in parts["changed"]]
            if rows:
                changed = True
                typer.echo(f"{section}:")
                for mark, r in rows:
                    typer.echo(f"  {mark} {_row(r)}")
        if not changed:
            typer.echo(f"no differences between {a!r} and {b!r}")

    _run_async(_run)


@campaign_app.command("new")
def campaign_new(
    world: str,
    branch: str = typer.Option("main", "--branch", help="branch to play on (default main)"),
    adopt: str = typer.Option(None, "--adopt", help="adopt an existing actor id as the PC"),
    pc: str = typer.Option(None, "--pc", help="create a fresh PC with this name"),
    participant: str = typer.Option(PARTICIPANT, "--participant", help="participant id"),
    seed: int = typer.Option(
        0, "--seed", help="mechanics RNG seed (docs/18 G-3) — pin it for reproducible combat"
    ),
    own_branch: bool = typer.Option(
        False, "--own-branch", help="a playthrough of its own: fork --branch and play there (D-100)"
    ),
    from_ref: str = typer.Option(
        None, "--from", help="with --own-branch: fork at this marker or commit, not the head"
    ),
    branch_name: str = typer.Option(
        None, "--branch-name", help="with --own-branch: the new branch's name (default play-…)"
    ),
    spec: str = typer.Option(
        None, "--spec", help="the PC's build as JSON, or @file.json (the ruleset's spec, D-112)"
    ),
    ruleset_id: str = typer.Option(
        None, "--ruleset", help="this campaign's own ruleset (D-112; default: inherit)"
    ),
    ruleset_config: str = typer.Option(
        None, "--ruleset-config", help="this campaign's own settings as JSON, or @file.json"
    ),
    encounters: str = typer.Option(
        "auto", "--encounters", help="auto (a fight is one beat) | turns (pick each action)"
    ),
    holdings: str = typer.Option(
        None, "--holdings", help="what the PC starts holding: JSON [{name, data?}] or @file (D-113)"
    ),
    character: str = typer.Option(
        None, "--character", help="begin as a character the world suggests (`world characters`)"
    ),
) -> None:
    """Start a campaign on a branch, binding a PC (adopt an existing actor, or create one).
    With --own-branch it gets a branch of its own, so it can later be removed alone (D-99).
    --ruleset / --ruleset-config give the campaign its own game (D-112); otherwise a fork plays
    the story it came from's, and any other branch its world's."""

    async def _run() -> None:
        if (adopt is None) == (pc is None and character is None):
            typer.echo(
                "provide exactly one of --adopt <actor_id> or --pc <name> (or --character)",
                err=True,
            )
            raise typer.Exit(1)
        store = build_store()
        await connect_store(store)
        try:
            w = await _world_or_exit(store, world)
            b = await store.get_branch_by_name(w.world_id, branch)
            if b is None:
                typer.echo(f"no such branch: {branch}", err=True)
                raise typer.Exit(1)
            if (from_ref is not None or branch_name is not None) and not own_branch:
                typer.echo("--from and --branch-name go with --own-branch", err=True)
                raise typer.Exit(1)
            if own_branch:
                from uro_core.timeline.playthrough import playthrough_branch

                try:
                    b = await playthrough_branch(
                        store, w.world_id, b, from_ref=from_ref, name=branch_name
                    )
                except (ValueError, KeyError) as exc:
                    typer.echo(f"error: {exc}", err=True)
                    raise typer.Exit(1) from exc
            try:  # from here on, a failure removes the playthrough's fork (D-100 review)
                # The campaign's game and its PC's build (D-112), through the one core path the
                # server uses: the named ruleset, else a fork's story's, else the world's.
                from uro_core.characters import start_campaign

                try:
                    campaign = await start_campaign(
                        store,
                        w.world_id,
                        b.branch_id,
                        participant_id=participant,
                        adopt_actor_id=adopt,
                        new_pc_name=pc,
                        spec=_json_option(spec, "--spec"),
                        ruleset_id=ruleset_id,
                        ruleset_config=_json_option(ruleset_config, "--ruleset-config"),
                        seed=seed,
                        encounters=encounters,
                        holdings=_json_list_option(holdings, "--holdings"),
                        character=character,
                    )
                except (CharSpecError, ValueError, KeyError) as exc:
                    _echo_refused(exc)
                    raise typer.Exit(1) from exc
            except BaseException:
                if own_branch:  # nothing half-made: the playthrough's fork goes too
                    await store.delete_branch(b.branch_id)
                raise
        finally:
            await store.close()
        who = f"adopted {adopt}" if adopt else f"new PC {pc!r}"
        typer.echo(f"campaign: {campaign.campaign_id}  (branch {b.name!r}, {who})")
        typer.echo(f"play it:  uro play {campaign.campaign_id}")

    _run_async(_run)


@campaign_app.command("encounter")
def campaign_encounter(
    campaign_id: str,
    participant: str = typer.Option(None, "--participant", help="whose fight (default: any)"),
    abandon: bool = typer.Option(
        False,
        "--abandon",
        help="end the fight without deciding it (D-114): sheets stay as they are",
    ),
) -> None:
    """The fight waiting on a player's choice in a campaign that plays fights turn by turn
    (D-112): whose turn it is and the actions to send (`/act` in `uro play`/`uro connect`).
    `--abandon` closes it undecided: nobody wins, is wounded or looted."""

    async def _run() -> None:
        store = build_store()
        await connect_store(store)
        try:
            c = await _campaign_or_exit(store, campaign_id)
            engine = Engine(
                store,
                build_router("stub", None),
                ruleset=await registry.resolve_for_campaign(store, c),
            )
            try:
                if abandon:
                    ended = await engine.abandon_fight(c, participant)
                    typer.echo(f"abandoned {ended}" if ended else "(no fight was open)")
                    return
                wait = await engine.fight_status(c, participant)
            except ChoiceRefused as exc:
                typer.echo(f"error: {exc}", err=True)
                raise typer.Exit(1) from exc
        finally:
            await store.close()
        if wait is None:
            typer.echo("(no fight is waiting on a choice)")
            return
        typer.echo(f"the fight {wait.encounter_id} waits on {wait.actor_id}:")
        for line in refusal_lines("", [a.model_dump() for a in wait.legal_actions])[1:]:
            typer.echo(line)

    _run_async(_run)


@campaign_app.command("time-skip")
def campaign_time_skip(
    campaign_id: str,
    days: int = typer.Option(..., "--days", min=1, help="in-fiction days to advance"),
    downtime: bool = typer.Option(
        True,
        "--downtime/--no-downtime",
        help="rest the sheets and mark a skip (default), or pass the days in play (D-80)",
    ),
) -> None:
    """Advance time ON the campaign's own branch and fire the world's downtime agenda rules (D-33).
    `--no-downtime` passes the days in play instead: the world's rules and agendas react, nothing
    rests (D-80). To skip time on a NEW branch, use `uro branch fork --time-skip-days`."""

    async def _run() -> None:
        store = build_store()
        await connect_store(store)
        try:
            c = await _campaign_or_exit(store, campaign_id)
            # downtime + agendas need no LLM, so a stub router suffices; the campaign's own ruleset
            # and settings decide what the downtime means (D-63)
            ruleset = await _time_skip_ruleset(registry.resolve_for_campaign(store, c))
            engine = Engine(store, build_router("stub", None), ruleset=ruleset)
            if downtime:
                await engine.agenda_tick(c.branch_id, days)
            else:
                await engine.pass_time(c, days, reason="operator")
            day = await store.current_world_time(c.branch_id)
        finally:
            await store.close()
        how = "" if downtime else " in play"
        typer.echo(f"advanced {days} day(s){how}; the campaign is now on day {day}")

    _run_async(_run)


@campaign_app.command("outcome")
def campaign_outcome(
    campaign_id: str,
    bundle_path: Path = typer.Argument(  # noqa: B008
        ...,
        exists=True,
        dir_okay=False,
        readable=True,
        help="an outcome bundle (JSON) from an external game",
    ),
) -> None:
    """Record an external game's encounter outcome (Chronicler mode, D-25/D-32) — the same
    trust-scoped distillation as the server's outcome endpoint, then the reaction rules."""

    async def _run() -> None:
        from uro_core.chronicler import OutcomeBundle, distill_outcome_with_receipt

        bundle = OutcomeBundle.model_validate_json(bundle_path.read_text())
        store = build_store()
        await connect_store(store)
        try:
            c = await _campaign_or_exit(store, campaign_id)
            result = await distill_outcome_with_receipt(store, c.branch_id, bundle)
            # commit + react in one call (B1): a pack rule on ActorDied must fire here too
            engine = Engine(store, build_router("stub", None))
            commit = await engine.append_and_react(c, result.events)
        finally:
            await store.close()
        typer.echo(f"committed {len(result.events)} event(s) → {commit.commit_id}")
        for r in result.receipt:
            typer.echo(f"  {_row(r.model_dump())}")

    _run_async(_run)


@campaign_app.command("end")
def campaign_end(
    campaign_id: str,
    marker: str = typer.Option(..., "--marker", help="name the closing commit (a fork root)"),
    outcome: str = typer.Option("", "--outcome", help="short outcome note"),
) -> None:
    """End a campaign: release its PCs to world NPCs and mark the closing commit."""

    async def _run() -> None:
        store = build_store()
        await connect_store(store)
        try:
            m = await store.end_campaign(campaign_id, marker, outcome=outcome)
        finally:
            await store.close()
        typer.echo(f"campaign ended; marker {m.name!r} → commit {m.commit_id}")

    _run_async(_run)


@campaign_app.command("join")
def campaign_join(
    campaign_id: str,
    participant: str = typer.Option(..., "--participant", help="joining participant id"),
    adopt: str = typer.Option(None, "--adopt", help="adopt an existing actor as this PC"),
    pc: str = typer.Option(None, "--pc", help="create a fresh PC with this name"),
    spec: str = typer.Option(
        None, "--spec", help="the PC's build as JSON, or @file.json (the ruleset's spec, D-112)"
    ),
    holdings: str = typer.Option(
        None, "--holdings", help="what the PC starts holding: JSON [{name, data?}] or @file (D-113)"
    ),
    character: str = typer.Option(
        None, "--character", help="begin as a character the world suggests (`world characters`)"
    ),
) -> None:
    """Seat an ADDITIONAL participant on a live campaign, binding their OWN PC (docs/08, OQ-7) —
    the party-join path. Round-robin free-roam then rotates turns across the party (`uro serve`
    with multiple --token spins up a PartyArbiter)."""

    async def _run() -> None:
        if (adopt is None) == (pc is None and character is None):
            typer.echo(
                "provide exactly one of --adopt <actor_id> or --pc <name> (or --character)",
                err=True,
            )
            raise typer.Exit(1)
        store = build_store()
        await connect_store(store)
        try:
            campaign = await store.get_campaign(campaign_id)
            if campaign is None:
                typer.echo(f"no such campaign: {campaign_id}", err=True)
                raise typer.Exit(1)
            # Sheet the PC from --spec under the campaign's game (D-112), as the server does.
            from uro_core.characters import join_campaign

            try:
                actor = await join_campaign(
                    store,
                    campaign,
                    participant_id=participant,
                    adopt_actor_id=adopt,
                    new_pc_name=pc,
                    spec=_json_option(spec, "--spec"),
                    holdings=_json_list_option(holdings, "--holdings"),
                    character=character,
                )
            except (CharSpecError, ValueError, KeyError) as exc:
                _echo_refused(exc)
                raise typer.Exit(1) from exc
        finally:
            await store.close()
        typer.echo(f"joined: participant {participant!r} → PC {actor}")

    _run_async(_run)


character_app = typer.Typer(
    no_args_is_help=True,
    help="A participant's character: preview a build, show it, rebuild it before play (D-112).",
)
app.add_typer(character_app, name="character")


@world_app.command("characters")
def world_characters(world: str) -> None:
    """The player characters a world's author suggests (D-113): start as one with
    `campaign new --character <id>`."""

    async def _run() -> None:
        store = build_store()
        await connect_store(store)
        try:
            w = await _world_or_exit(store, world)
            suggested = await store.world_characters(w.main_branch_id)
        finally:
            await store.close()
        if not suggested:
            typer.echo("(the world suggests no characters)")
        for c in suggested:
            tag = "" if c.get("provenance", "author") == "author" else f" [{c['provenance']}]"
            typer.echo(
                f"{c['id']}  {c['name']}{tag}" + (f" — {c['line']}" if c.get("line") else "")
            )

    _run_async(_run)


@character_app.command("show")
def character_show(
    campaign_id: str,
    participant: str = typer.Option(PARTICIPANT, "--participant", help="whose character"),
) -> None:
    """A participant's character: name, sheet, what it holds, and whether its build is open."""

    async def _run() -> None:
        from uro_core.characters import own_character

        store = build_store()
        await connect_store(store)
        try:
            c = await _campaign_or_exit(store, campaign_id)
            try:
                view = await own_character(store, c, participant)
            except KeyError as exc:
                typer.echo(f"error: {exc.args[0]}", err=True)
                raise typer.Exit(1) from exc
        finally:
            await store.close()
        state = "open until the first beat" if view.build_open else f"frozen: {view.frozen_reason}"
        typer.echo(f"{view.name}  [{view.actor_id}]  ruleset {view.ruleset}  build {state}")
        typer.echo(json.dumps(view.sheet, indent=2, sort_keys=True))
        for c in view.choices:  # D-113: what the ruleset left for this player to decide
            typer.echo(f"  ? {c.id}: {c.prompt}")
            for o in c.options:
                typer.echo(f"      {json.dumps(o, sort_keys=True)}")
        for h in view.holdings:
            typer.echo(
                f"  holds {h['name']} [{h['item_id']}]" + (f" {h['data']}" if h["data"] else "")
            )

    _run_async(_run)


@character_app.command("preview")
def character_preview(
    target: str = typer.Argument(..., help="a world (a new campaign's game) or a campaign id"),
    spec: str = typer.Option(None, "--spec", help="the build as JSON, or @file.json"),
    branch: str = typer.Option("main", "--branch", help="for a world: the branch to start on"),
    ruleset_id: str = typer.Option(None, "--ruleset", help="for a world: a campaign's own ruleset"),
    ruleset_config: str = typer.Option(
        None, "--ruleset-config", help="for a world: a campaign's own settings as JSON"
    ),
) -> None:
    """The sheet a build would make, or the ruleset's problems with it. Writes nothing."""

    async def _run() -> None:
        from uro_core.characters import preview_character

        store = build_store()
        await connect_store(store)
        try:
            data = _json_option(spec, "--spec")
            campaign = await store.get_campaign(target)
            try:
                if campaign is not None:
                    preview = await preview_character(
                        store, branch_id=campaign.branch_id, spec=data, campaign=campaign
                    )
                else:
                    w = await _world_or_exit(store, target)
                    b = await store.get_branch_by_name(w.world_id, branch)
                    if b is None:
                        typer.echo(f"no such branch: {branch}", err=True)
                        raise typer.Exit(1)
                    preview = await preview_character(
                        store,
                        branch_id=b.branch_id,
                        spec=data,
                        ruleset_id=ruleset_id,
                        ruleset_config=_json_option(ruleset_config, "--ruleset-config"),
                    )
            except (ValueError, KeyError) as exc:
                _echo_refused(exc)
                raise typer.Exit(1) from exc
        finally:
            await store.close()
        left = (preview.guidance or {}).get("left") or []
        if not preview.ok:
            _echo_refused(CharSpecError(preview.problems))
            if left:  # D-114: the ruleset's own count of what the build still wants
                typer.echo(f"still to do: {json.dumps(left)}", err=True)
            raise typer.Exit(1)
        typer.echo(f"ok ({preview.ruleset}):")
        typer.echo(json.dumps(preview.sheet, indent=2, sort_keys=True))
        if left:
            typer.echo(f"still to do: {json.dumps(left)}")

    _run_async(_run)


@character_app.command("propose")
def character_propose(
    target: str = typer.Argument(..., help="a world (a new campaign's game) or a campaign id"),
    description: str = typer.Argument(..., help="the player's words for their character"),
    provider: str = typer.Option("openai", help="stub | local | openai | anthropic"),
    model: str = typer.Option(None, help="model id for the worldsmith role"),
    branch: str = typer.Option("main", "--branch", help="for a world: the branch to start on"),
    ruleset_id: str = typer.Option(None, "--ruleset", help="for a world: a campaign's own ruleset"),
    ruleset_config: str = typer.Option(
        None, "--ruleset-config", help="for a world: a campaign's own settings as JSON"
    ),
) -> None:
    """Propose a build from a description through the model, checked like a preview (D-112). Saves
    nothing: pass the printed spec to `campaign new|join --spec`."""

    async def _run() -> None:
        from uro_core.characters import propose_character
        from uro_core.errors import ProviderError

        store = build_store()
        await connect_store(store)
        try:
            campaign = await store.get_campaign(target)
            if campaign is not None:
                branch_id = campaign.branch_id
            else:
                w = await _world_or_exit(store, target)
                b = await store.get_branch_by_name(w.world_id, branch)
                if b is None:
                    typer.echo(f"no such branch: {branch}", err=True)
                    raise typer.Exit(1)
                branch_id = b.branch_id
            router = build_router(provider, model)
            router.recorder = store.record_llm_call
            try:
                proposal = await propose_character(
                    store,
                    router,
                    branch_id=branch_id,
                    description=description,
                    campaign=campaign,
                    ruleset_id=ruleset_id,
                    ruleset_config=_json_option(ruleset_config, "--ruleset-config"),
                )
            except (ProviderError, ValueError, KeyError) as exc:
                _echo_refused(exc)
                raise typer.Exit(1) from exc
        finally:
            await store.close()
        typer.echo(
            f"{'ok' if proposal.ok else 'not buildable'} ({proposal.ruleset})"
            + (f": {proposal.name}" if proposal.name else "")
        )
        typer.echo(json.dumps(proposal.spec, indent=2, sort_keys=True))
        if not proposal.ok:
            _echo_refused(CharSpecError(proposal.problems))
            raise typer.Exit(1)

    _run_async(_run)


@character_app.command("award")
def character_award(
    campaign_id: str,
    award: str = typer.Argument(..., help="the ruleset's award as JSON, e.g. '{\"levels\": 1}'"),
    participant: str = typer.Option(PARTICIPANT, "--participant", help="whose character"),
) -> None:
    """Give a character growth the story earned (D-157), by its ruleset's own rules."""

    async def _run() -> None:
        from uro_core.characters import ChoiceError, award_character

        store = build_store()
        await connect_store(store)
        try:
            c = await _campaign_or_exit(store, campaign_id)
            try:
                view = await award_character(
                    store, c, participant, _json_option(award, "award") or {}
                )
            except (CharSpecError, ChoiceError, KeyError) as exc:
                _echo_refused(exc)
                raise typer.Exit(1) from exc
        finally:
            await store.close()
        left = ", ".join(ch.id for ch in view.choices) or "none"
        typer.echo(f"awarded; choices left: {left}")

    _run_async(_run)


@character_app.command("choose")
def character_choose(
    campaign_id: str,
    choice_id: str,
    answer: str = typer.Argument(..., help='the answer as JSON, e.g. \'{"ability": "CON"}\''),
    participant: str = typer.Option(PARTICIPANT, "--participant", help="whose character"),
) -> None:
    """Answer a choice the ruleset left on a character (D-113): `uro character show` lists them."""

    async def _run() -> None:
        from uro_core.characters import ChoiceError, answer_character_choice

        store = build_store()
        await connect_store(store)
        try:
            c = await _campaign_or_exit(store, campaign_id)
            try:
                view = await answer_character_choice(
                    store, c, participant, choice_id, _json_option(answer, "answer") or {}
                )
            except (CharSpecError, ChoiceError, KeyError) as exc:
                _echo_refused(exc)
                raise typer.Exit(1) from exc
        finally:
            await store.close()
        left = ", ".join(ch.id for ch in view.choices) or "none"
        typer.echo(f"answered; choices left: {left}")

    _run_async(_run)


@character_app.command("rebuild")
def character_rebuild(
    campaign_id: str,
    participant: str = typer.Option(PARTICIPANT, "--participant", help="whose character"),
    spec: str = typer.Option(None, "--spec", help="the new build as JSON, or @file.json"),
    name: str = typer.Option(None, "--name", help="a new name"),
    holdings: str = typer.Option(
        None, "--holdings", help="replace the chosen holdings: JSON [{name, data?}] or @file"
    ),
) -> None:
    """Replace a character's build, name and/or chosen holdings before the story starts (until the
    first beat after it was bound); after that only play changes a character."""

    async def _run() -> None:
        from uro_core.characters import CharacterFrozen, rebuild_character

        store = build_store()
        await connect_store(store)
        try:
            c = await _campaign_or_exit(store, campaign_id)
            try:
                view = await rebuild_character(
                    store,
                    c,
                    participant,
                    spec=_json_option(spec, "--spec"),
                    name=name,
                    holdings=_json_list_option(holdings, "--holdings"),
                )
            except (CharSpecError, CharacterFrozen, KeyError) as exc:
                _echo_refused(exc)
                raise typer.Exit(1) from exc
        finally:
            await store.close()
        typer.echo(f"rebuilt: {view.name} [{view.actor_id}]")

    _run_async(_run)


@app.command("dry-run")
def dry_run(
    campaign_id: str,
    intent: str,
    provider: str = typer.Option("stub", help="stub | local | openai | anthropic"),
    model: str = typer.Option(None, help="model id for local/openai/anthropic providers"),
    role_model: list[str] = typer.Option(  # noqa: B008 (typer DI-style default, like every option here)
        None, "--role-model", help="per-role model override, repeatable: role=spec (docs/04)"
    ),
) -> None:
    """Dry-run a beat (docs/09 creator loop): show the events it WOULD commit, without writing.
    Nothing enters the log — the campaign is untouched."""
    role_models = parse_role_models(role_model)

    async def _run() -> None:
        store = build_store()
        await connect_store(store)
        try:
            campaign = await store.get_campaign(campaign_id)
            if campaign is None:
                typer.echo(f"no such campaign: {campaign_id}", err=True)
                raise typer.Exit(1)
            engine = Engine(
                store,
                build_router(provider, model, role_models),
                ruleset=await registry.resolve_for_campaign(store, campaign),
            )
            events = await engine.preview_beat(campaign, PARTICIPANT, intent)
        finally:
            await store.close()
        typer.echo(f"dry-run {intent!r}: {len(events)} event(s) would commit (nothing written):")
        for e in events:
            refs = f"  → {e.entity_refs}" if e.entity_refs else ""
            typer.echo(f"  {e.event_type}{refs}")

    _run_async(_run)


@app.command()
def consistency(campaign_id: str) -> None:
    """Report the narrator contradiction-survival rate (thesis proxy metric T2).

    Counts narrator-asserted claims that survived the extractor's contradiction gauntlet
    (i.e. were not flagged as contradicting recalled state); a fact a later change superseded
    (D-70) counts neither way. This is a PROXY — it only
    catches contradictions the extractor self-flagged, not all narration-vs-truth
    disagreement — best read as a regression trend, not ground-truth verification.
    """

    async def _run() -> None:
        store = build_store()
        await connect_store(store)
        try:
            campaign = await store.get_campaign(campaign_id)
            if campaign is None:
                typer.echo(f"no such campaign: {campaign_id}", err=True)
                raise typer.Exit(1)
            consistent, total = await store.fact_consistency(campaign.branch_id)
        finally:
            await store.close()
        ratio = consistent / total if total else 1.0
        typer.echo(
            f"T2 (proxy): {consistent}/{total} narrator claims survived the contradiction "
            f"gauntlet ({ratio:.0%}) — regression trend, not ground-truth verification"
        )

    _run_async(_run)


@codex_app.command("add")
def codex_add(
    campaign_id: str,
    text: str,
    participant: str = typer.Option(PARTICIPANT, "--participant", help="whose codex"),
    key: str = typer.Option(
        None, "--key", help="dedup key (re-adding overwrites); default: content hash"
    ),
    pinned: bool = typer.Option(False, "--pinned", help="always surface (vs only when mentioned)"),
    ref: list[str] = typer.Option(  # noqa: B008 (typer DI-style default)
        None,
        "--ref",
        help="entity trigger, repeatable: a term/name that surfaces this note (e.g. vault)",
    ),
) -> None:
    """Record an out-of-world player note (docs/18 B8) that survives a fork — the player's private
    edge across loops/lives. It never becomes canon and no NPC ever knows it."""

    async def _run() -> None:
        store = build_store()
        await connect_store(store)
        try:
            campaign = await store.get_campaign(campaign_id)
            if campaign is None:
                typer.echo(f"no such campaign: {campaign_id}", err=True)
                raise typer.Exit(1)
            if key and "/" in key:
                typer.echo("a key can't contain '/'", err=True)
                raise typer.Exit(1)
            used = await store.participant_remember(
                participant, campaign.world_id, text, key=key, pinned=pinned, entity_refs=ref or []
            )
        finally:
            await store.close()
        typer.echo(
            f"codex: noted for {participant!r} (key {used!r}){' [pinned]' if pinned else ''}"
        )

    _run_async(_run)


@codex_app.command("remove")
def codex_remove(
    campaign_id: str,
    key: str,
    participant: str = typer.Option(PARTICIPANT, "--participant", help="whose codex"),
) -> None:
    """Remove one out-of-world note by its key (`uro codex list` shows the keys; D-134)."""

    async def _run() -> None:
        store = build_store()
        await connect_store(store)
        try:
            campaign = await store.get_campaign(campaign_id)
            if campaign is None:
                typer.echo(f"no such campaign: {campaign_id}", err=True)
                raise typer.Exit(1)
            gone = await store.participant_forget(participant, campaign.world_id, key)
        finally:
            await store.close()
        if not gone:
            typer.echo(f"no note with key {key!r} for {participant!r}", err=True)
            raise typer.Exit(1)
        typer.echo(f"codex: removed {key!r} for {participant!r}")

    _run_async(_run)


@codex_app.command("list")
def codex_list(
    campaign_id: str,
    participant: str = typer.Option(PARTICIPANT, "--participant", help="whose codex"),
) -> None:
    """List a participant's out-of-world notes for this campaign's world."""

    async def _run() -> None:
        store = build_store()
        await connect_store(store)
        try:
            campaign = await store.get_campaign(campaign_id)
            if campaign is None:
                typer.echo(f"no such campaign: {campaign_id}", err=True)
                raise typer.Exit(1)
            notes = await store.participant_notes(participant, campaign.world_id)
        finally:
            await store.close()
        if not notes:
            typer.echo(f"codex empty for {participant!r}")
            return
        for n in notes:
            tag = (
                " [pinned]"
                if n.pinned
                else (f"  (on: {', '.join(n.entity_refs)})" if n.entity_refs else "")
            )
            typer.echo(f"- [{n.key}] {n.text}{tag}")

    _run_async(_run)


# --- Model-connection registry (D-47, docs/20) — direct-DB config of the LLM provider registry.
# A server API mirror (for remote clients) lands in the next slice; today these edit the
# instance's DB directly (operator with DB access), like `uro world`/`uro campaign`.


@provider_app.command("add")
def provider_add(
    name: str = typer.Argument(..., help="a display label for this connection"),
    provider: str = typer.Option(
        ...,
        "--provider",
        help="provider kind: openai | anthropic | openai_compat | local | stub | claude_cli | "
        "codex_cli (the last two run the installed, logged-in CLI; --base-url = its path)",
    ),
    base_url: str = typer.Option(None, "--base-url", help="per-connection endpoint override"),
    api_key: str = typer.Option(
        None,
        "--api-key",
        help="an API key to store ENCRYPTED (needs URO_SECRET_KEY) — creates + links a credential",
    ),
    credential: str = typer.Option(
        None, "--credential", help="reuse an EXISTING credential id instead of --api-key"
    ),
) -> None:
    """Register a model connection (a provider endpoint). With --api-key it also stores an encrypted
    credential and links it; a keyless provider (local/stub) needs neither."""

    async def _run() -> None:
        if api_key and credential:
            raise ValueError("pass either --api-key or --credential, not both")
        from uro_core.providers.registry import check_cli_command

        check_cli_command(provider, base_url)
        store = build_store()
        await connect_store(store)
        try:
            auth_id: str | None = None
            if api_key:
                auth_id = await store.add_credential(provider=provider, access_token=api_key)
            elif credential:
                if all(c.id != credential for c in await store.list_credentials()):
                    raise ValueError(f"no such credential: {credential}")
                auth_id = credential
            cid = await store.add_connection(
                name=name, provider=provider, base_url=base_url or None, auth_id=auth_id
            )
        finally:
            await store.close()
        typer.echo(f"connection: {cid}  ({name} → {provider})")
        if auth_id:
            typer.echo(f"credential: {auth_id}  (encrypted at rest)")
        # Steer toward binding `default` FIRST — a registry with role bindings but no `default`
        # is refused at serve/reload (unbound roles would crash a beat; holistic review).
        typer.echo(f"\nbind the default role:  uro provider bind default {cid} <model>")

    _run_async(_run)


@provider_app.command("list")
def provider_list() -> None:
    """Show the registry: connections, role bindings, and credential metadata (never secrets)."""

    async def _run() -> None:
        store = build_store()
        await connect_store(store)
        try:
            connections = await store.list_connections()
            bindings = await store.list_role_bindings()
            credentials = await store.list_credentials()
        finally:
            await store.close()
        typer.echo("connections:")
        if not connections:
            typer.echo("  (none — add one with `uro provider add`)")
        for c in connections:
            base = f" @{c.base_url}" if c.base_url else ""
            auth = f" auth={c.auth_id}" if c.auth_id else " (keyless)"
            disabled = "" if c.is_enabled else " [disabled]"
            typer.echo(f"  {c.id}  {c.name} → {c.provider}{base}{auth}{disabled}")
        typer.echo("role bindings:")
        if not bindings:
            typer.echo("  (none — the server falls back to the --provider/uro.toml seed)")
        for b in bindings:
            effort = f" (effort {b.reasoning_effort})" if b.reasoning_effort else ""
            typer.echo(f"  {b.role:<9} → {b.connection_id} : {b.model}{effort}")
        if credentials:
            typer.echo("credentials:")
            for cr in credentials:
                has = "  (access_token set)" if cr.has_access_token else ""
                typer.echo(f"  {cr.id}  {cr.provider}  {cr.auth_mode}{has}")

    _run_async(_run)


@provider_app.command("rm")
def provider_rm(
    connection_id: str = typer.Argument(..., help="the connection id to delete"),
) -> None:
    """Delete a connection (its role bindings cascade → those roles fall back to `default`). Its
    credential is kept — another connection may share it; remove it with `credential rm`."""

    async def _run() -> None:
        store = build_store()
        await connect_store(store)
        try:
            ok = await store.delete_connection(connection_id)
        finally:
            await store.close()
        typer.echo("deleted" if ok else f"no such connection: {connection_id}")

    _run_async(_run)


@credential_app.command("rm")
def provider_credential_rm(
    credential_id: str = typer.Argument(..., help="the credential id to delete"),
    force: bool = typer.Option(
        False, "--force", help="delete even if connections use it (they become unauthenticated)"
    ),
) -> None:
    """Delete a stored credential. Connections linked to it are UNLINKED, not deleted (docs/20), so
    a credential still in use is refused unless --force."""

    async def _run() -> None:
        store = build_store()
        await connect_store(store)
        try:
            if all(c.id != credential_id for c in await store.list_credentials()):
                raise ValueError(f"no such credential: {credential_id}")
            linked = [c.id for c in await store.list_connections() if c.auth_id == credential_id]
            if linked and not force:
                raise ValueError(
                    f"credential {credential_id} is used by {', '.join(linked)} — delete those "
                    "connections first, or pass --force to leave them unauthenticated"
                )
            await store.delete_credential(credential_id)
        finally:
            await store.close()
        typer.echo("deleted")
        if linked:
            typer.echo(f"unlinked (now unauthenticated): {', '.join(linked)}")

    _run_async(_run)


@provider_app.command("enable")
def provider_enable(connection_id: str) -> None:
    """Enable a connection (a disabled one is skipped when the router is built)."""
    _set_enabled(connection_id, True)


@provider_app.command("disable")
def provider_disable(connection_id: str) -> None:
    """Disable a connection without deleting it or its role bindings."""
    _set_enabled(connection_id, False)


def _set_enabled(connection_id: str, enabled: bool) -> None:
    async def _run() -> None:
        store = build_store()
        await connect_store(store)
        try:
            ok = await store.set_connection_enabled(connection_id, enabled)
        finally:
            await store.close()
        if not ok:
            raise ValueError(f"no such connection: {connection_id}")
        typer.echo(f"{'enabled' if enabled else 'disabled'} {connection_id}")

    _run_async(_run)


@provider_app.command("link")
def provider_link(
    connection_id: str,
    credential_id: str = typer.Argument(..., help="the credential the connection should use"),
) -> None:
    """Point a connection at another stored credential (e.g. after `credential add`)."""
    _set_credential(connection_id, credential_id)


@provider_app.command("unlink")
def provider_unlink(connection_id: str) -> None:
    """Remove a connection's credential, leaving it unauthenticated."""
    _set_credential(connection_id, None)


def _set_credential(connection_id: str, credential_id: str | None) -> None:
    async def _run() -> None:
        store = build_store()
        await connect_store(store)
        try:
            ok = await store.set_connection_credential(connection_id, credential_id)
        finally:
            await store.close()
        if not ok:
            raise ValueError(f"no such connection: {connection_id}")
        typer.echo(f"{'linked' if credential_id else 'unlinked'} {connection_id}{_RELOAD_HINT}")

    _run_async(_run)


_RELOAD_HINT = "  (a running server uses it after `uro provider reload`)"


@provider_app.command("refresh")
def provider_refresh(connection_id: str) -> None:
    """Discover a connection's models (a LIVE provider call) and cache them with their modality."""

    async def _run() -> None:
        import httpx  # via uro-core[llm]
        from uro_core.providers.registry import refresh_connection_models

        store = build_store()
        await connect_store(store)
        try:
            if await store.get_connection(connection_id) is None:
                raise ValueError(f"no such connection: {connection_id}")
            try:
                models = await refresh_connection_models(store, connection_id)
            except (httpx.HTTPError, OSError) as exc:
                # The exception text can carry the plaintext key (the server's holistic HIGH):
                # report only its type.
                raise RuntimeError(f"model discovery failed ({type(exc).__name__})") from exc
        finally:
            await store.close()
        typer.echo(f"{len(models)} model(s):")
        for m in models:
            typer.echo(f"  {m['id']}  ({m.get('modality', '?')})")

    _run_async(_run)


@provider_app.command("test")
def provider_test(
    connection_id: str,
    model: str = typer.Option("", "--model", help="the model to probe (default: a known-good one)"),
    reasoning_effort: str = typer.Option(
        "", "--reasoning-effort", help="send this effort too, to check the model accepts it (D-71)"
    ),
) -> None:
    """Probe a connection with one tiny call. Exits 1 if the provider refuses it."""

    async def _run() -> None:
        from uro_core.providers.registry import probe_connection

        store = build_store()
        await connect_store(store)
        try:
            if await store.get_connection(connection_id) is None:
                raise ValueError(f"no such connection: {connection_id}")
            result = await probe_connection(
                store, connection_id, model, reasoning_effort=reasoning_effort or None
            )
        finally:
            await store.close()
        typer.echo(("ok: " if result["ok"] else "failed: ") + result["detail"])
        if not result["ok"]:
            raise typer.Exit(1)

    _run_async(_run)


@provider_app.command("reload")
def provider_reload(
    server: str = typer.Option("http://127.0.0.1:8000", help="server base URL"),
    token: str = typer.Option(..., help="an operator --admin-token"),
) -> None:
    """Make a RUNNING `uro serve` rebuild its router from the registry. The `uro provider` commands
    edit the database; a server only sees the change after a reload (or a restart)."""
    out = _server_post(server, "/providers/reload", token, {})
    typer.echo("reloaded" if out.get("reloaded") else f"not reloaded: {out.get('detail', out)}")


@credential_app.command("add")
def provider_credential_add(
    provider: str = typer.Option(..., "--provider", help="the provider kind it authenticates"),
    api_key: str = typer.Option(..., "--api-key", help="stored ENCRYPTED (needs URO_SECRET_KEY)"),
) -> None:
    """Store an API key on its own, to link to connections with `provider add --credential`."""

    async def _run() -> None:
        store = build_store()
        await connect_store(store)
        try:
            cred = await store.add_credential(provider=provider, access_token=api_key)
        finally:
            await store.close()
        typer.echo(f"credential: {cred}  (encrypted at rest)")

    _run_async(_run)


@credential_app.command("rotate")
def provider_credential_rotate(
    credential_id: str,
    api_key: str = typer.Option(..., "--api-key", help="the new key, stored ENCRYPTED"),
) -> None:
    """Replace a stored key in place: every connection linked to it uses the new key, with no
    connection or role binding rebuilt."""

    async def _run() -> None:
        store = build_store()
        await connect_store(store)
        try:
            cred = next((c for c in await store.list_credentials() if c.id == credential_id), None)
            if cred is not None and cred.auth_mode != "api_key":
                # its stored refresh token belongs to the OLD grant, and would restore the old login
                raise ValueError(
                    f"{credential_id} is an OAuth login ({cred.auth_mode}) — log in again instead"
                )
            ok = await store.update_credential_tokens(credential_id, access_token=api_key)
            users = [c.id for c in await store.list_connections() if c.auth_id == credential_id]
        finally:
            await store.close()
        if not ok:
            raise ValueError(f"no such credential: {credential_id}")
        used = f" — used by {', '.join(users)}" if users else " — no connection uses it yet"
        typer.echo(f"rotated {credential_id}{used}{_RELOAD_HINT}")

    _run_async(_run)


@policy_app.command("show")
def policy_show() -> None:
    """Show which emergent categories play may create."""

    async def _run() -> None:
        store = build_store()
        await connect_store(store)
        try:
            policy = await store.get_extraction_policy()
        finally:
            await store.close()
        for name, on in policy.model_dump().items():
            typer.echo(f"{name.removeprefix('extract_'):<9} {'on' if on else 'off'}")

    _run_async(_run)


@policy_app.command("set")
def policy_set(
    actors: bool = typer.Option(None, "--actors/--no-actors"),
    places: bool = typer.Option(None, "--places/--no-places"),
    factions: bool = typer.Option(None, "--factions/--no-factions"),
    threads: bool = typer.Option(None, "--threads/--no-threads"),
    claims: bool = typer.Option(
        None, "--claims/--no-claims", help="claims and beliefs; recall degrades without them"
    ),
) -> None:
    """Turn emergent categories on or off; unnamed ones are left as they are."""
    flags = {"actors": actors, "places": places, "factions": factions, "threads": threads}
    flags["claims"] = claims
    updates = {f"extract_{k}": v for k, v in flags.items() if v is not None}

    async def _run() -> None:
        if not updates:
            raise ValueError("name at least one category, e.g. --no-places")
        store = build_store()
        await connect_store(store)
        try:
            policy = (await store.get_extraction_policy()).model_copy(update=updates)
            await store.set_extraction_policy(policy)
        finally:
            await store.close()
        for name, on in policy.model_dump().items():
            typer.echo(f"{name.removeprefix('extract_'):<9} {'on' if on else 'off'}")

    _run_async(_run)


@provider_app.command("bind")
def provider_bind(
    role: str = typer.Argument(..., help=f"one of: {', '.join(_ROLES)}"),
    connection_id: str = typer.Argument(...),
    model: str = typer.Argument(..., help="a model id offered by the connection's provider"),
    reasoning_effort: str = typer.Option(
        "",
        "--reasoning-effort",
        help="how hard a reasoning model thinks: none|minimal|low|medium|high|xhigh (D-71; "
        "omit for the provider's default). `low` on the extractor cut its latency ~40% in replays "
        "(check a model accepts it with `uro provider test --reasoning-effort`).",
    ),
) -> None:
    """Bind an engine role to a connection + model. `default` backs any unbound role."""

    async def _run() -> None:
        from uro_core.providers.registry import check_reasoning_effort, classify_modality

        if role not in _ROLES:
            raise ValueError(f"unknown role {role!r}; one of: {', '.join(_ROLES)}")
        store = build_store()
        await connect_store(store)
        try:
            conn = await store.get_connection(connection_id)
            if conn is None:
                raise ValueError(f"no such connection: {connection_id}")
            # Match the server's embedder-modality guard (D-47): the embedder needs an EMBEDDING
            # model, so reject a chat model here too — else the binding fails only at runtime, and a
            # codex/anthropic model (always "chat") could silently break semantic memory (review).
            if role == "embedder" and classify_modality(conn.provider, model) == "chat":
                raise ValueError(
                    f"the embedder role needs an embedding model, not {model!r} "
                    f"(a chat model on provider {conn.provider!r})"
                )
            effort = check_reasoning_effort(conn, reasoning_effort)
            await store.set_role_binding(role, connection_id, model, reasoning_effort=effort)
        finally:
            await store.close()
        typer.echo(
            f"bound {role} → {connection_id} : {model}" + (f" (effort {effort})" if effort else "")
        )

    _run_async(_run)


@provider_app.command("unbind")
def provider_unbind(role: str = typer.Argument(..., help="the role to unbind")) -> None:
    """Remove a role binding (that role falls back to `default`)."""

    async def _run() -> None:
        store = build_store()
        await connect_store(store)
        try:
            ok = await store.delete_role_binding(role)
        finally:
            await store.close()
        typer.echo("unbound" if ok else f"no binding for role: {role}")

    _run_async(_run)


@provider_app.command("codex-login")
def provider_codex_login(
    name: str = typer.Option("codex", "--name", help="a display label for the connection"),
    no_browser: bool = typer.Option(
        False, "--no-browser", help="don't try to open the authorization page automatically"
    ),
) -> None:
    """Connect a Codex (ChatGPT-subscription) provider via OpenAI's OAuth device login. Prints a
    code to enter on the authorization page, then polls until you approve — no API key. UNOFFICIAL:
    uses a consumer ChatGPT subscription; may breach OpenAI's terms (needs URO_SECRET_KEY)."""

    async def _run() -> None:
        from uro_core.providers import codex_auth

        try:
            dc = await codex_auth.request_device_code()
            typer.echo(f"\n  Enter this code on the OpenAI authorization page:  {dc['user_code']}")
            typer.echo(f"  Authorization page:  {dc['verification_uri']}\n")
            if not no_browser:
                with contextlib.suppress(Exception):  # opening a browser is best-effort
                    webbrowser.open(dc["verification_uri"])
            typer.echo("Waiting for you to authorize with OpenAI… (Ctrl-C to cancel)")

            deadline = time.monotonic() + dc["expires_in"]
            payload = None
            while time.monotonic() < deadline:
                await asyncio.sleep(dc["interval"])
                payload = await codex_auth.poll_device_auth(dc["device_auth_id"], dc["user_code"])
                if payload is not None:
                    break
            if payload is None:
                raise ValueError("the login timed out before you approved the code — try again")
            tokens = await codex_auth.exchange_code(
                payload["authorization_code"], payload["code_verifier"]
            )
        except codex_auth.CodexAuthError as exc:
            raise ValueError(f"codex login failed: {exc}") from exc

        store = build_store()
        await connect_store(store)
        try:
            cred_id = await store.add_credential(
                provider="codex",
                access_token=tokens["access_token"],
                refresh_token=tokens.get("refresh_token"),
                auth_mode="oauth_device",
            )
            conn_id = await store.add_connection(name=name, provider="codex", auth_id=cred_id)
            models: list[dict[str, str]] = []
            try:
                models = await codex_auth.discover_codex_models(tokens["access_token"])
                await store.set_connection_models(conn_id, models)
            except Exception:
                pass
        finally:
            await store.close()
        typer.echo(f"\nconnected: {conn_id}  ({name} → codex)")
        if models:
            typer.echo("models: " + ", ".join(m["id"] for m in models))
        typer.echo(f"\nbind the default role:  uro provider bind default {conn_id} <model>")

    _run_async(_run)
