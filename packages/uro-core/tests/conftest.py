import asyncio
import os
from collections.abc import AsyncIterator

import asyncpg
import pytest
import pytest_asyncio
from uro_core.adapters.postgres.store import PostgresEventStore

# Each run gets a database of its own on the local server, made on first use and dropped at the end:
# never the `uro` DB the running instance (`uro serve` and its clients) uses, never what an earlier
# run left (tests make worlds and don't roll back, and a database that only grew made the suite 14
# times slower), and never another run's when two go at once. An explicit URO_DATABASE_URL (CI, or
# an override) is used as it is and left alone.
_EXPLICIT = os.environ.get("URO_DATABASE_URL")
_REQUIRED = bool(_EXPLICIT or os.environ.get("CI"))
_SERVER = "postgresql://uro:uro@localhost:5433"
_PREFIX = "uro_test_"
_NAME = f"{_PREFIX}{os.getpid()}"
DSN = _EXPLICIT or f"{_SERVER}/{_NAME}"

_ensured = False


def _alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


async def _ensure_test_db() -> None:
    """Make this run's database (local only; once per session), and drop those of runs that died."""
    global _ensured
    if _ensured or _EXPLICIT:
        return
    admin = await asyncpg.connect(f"{_SERVER}/uro")
    try:
        names = await admin.fetch(
            "SELECT datname FROM pg_database WHERE starts_with(datname, $1)", _PREFIX
        )
        for name in (r["datname"] for r in names):
            pid = name.removeprefix(_PREFIX)
            if name == _NAME or (pid.isdigit() and not _alive(int(pid))):
                await admin.execute(f'DROP DATABASE IF EXISTS "{name}" WITH (FORCE)')
        await admin.execute(f'CREATE DATABASE "{_NAME}"')
    finally:
        await admin.close()
    _ensured = True


def pytest_sessionfinish() -> None:
    if not _ensured:
        return

    async def _drop() -> None:
        admin = await asyncpg.connect(f"{_SERVER}/uro")
        try:
            await admin.execute(f'DROP DATABASE IF EXISTS "{_NAME}" WITH (FORCE)')
        finally:
            await admin.close()

    asyncio.run(_drop())


@pytest_asyncio.fixture
async def store() -> AsyncIterator[PostgresEventStore]:
    """A connected, migrated store on the DEDICATED test DB — skips if no DB is reachable."""
    s = PostgresEventStore(DSN)
    try:
        await _ensure_test_db()
        await s.connect()
    except (OSError, asyncpg.PostgresError) as exc:  # pragma: no cover - env dependent
        if _REQUIRED:  # CI, or a database asked for by name: half a suite must not read as green
            pytest.fail(f"Postgres unavailable at {DSN} ({exc})")
        pytest.skip(f"Postgres unavailable at {DSN} ({exc})")
    try:
        await s.migrate()
        yield s
    finally:
        await s.close()
