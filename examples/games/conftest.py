"""The games' tests get a database of their own, made fresh: never the `uro` your worlds are in."""

import asyncio
import contextlib
import os

import asyncpg

_SERVER = "postgresql://uro:uro@localhost:5433"
_NAME = "uro_examples"


async def _fresh() -> None:
    admin = await asyncpg.connect(f"{_SERVER}/uro")
    try:
        await admin.execute(f"DROP DATABASE IF EXISTS {_NAME} WITH (FORCE)")
        await admin.execute(f"CREATE DATABASE {_NAME}")
    finally:
        await admin.close()


if "URO_DATABASE_URL" not in os.environ:  # set (CI, an override): used as it is
    os.environ["URO_DATABASE_URL"] = f"{_SERVER}/{_NAME}"
    with contextlib.suppress(OSError, asyncpg.PostgresError):  # no Postgres: the tests skip
        asyncio.run(_fresh())
