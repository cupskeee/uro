"""One world's rows are found by index: without it, listing worlds read every commit per world."""

from uro_core.adapters.postgres.store import PostgresEventStore


async def test_a_worlds_own_rows_are_found_by_index(store: PostgresEventStore) -> None:
    async with store.pool.acquire() as conn:
        rows = await conn.fetch(
            "SELECT t.relname AS tbl, a.attname AS col FROM pg_index i "
            "JOIN pg_class t ON t.oid = i.indrelid "
            "JOIN pg_attribute a ON a.attrelid = t.oid AND a.attnum = i.indkey[0]"
        )
    leading = {(r["tbl"], r["col"]) for r in rows}
    for wanted in (("commits", "world_id"), ("campaigns", "world_id"), ("branches", "world_id")):
        assert wanted in leading, wanted
