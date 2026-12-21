"""Migrations and models agree: after `alembic upgrade head`, autogenerate
against Base.metadata finds nothing to do.

Catches a model change shipped without its migration (or a hand-edited
migration that no longer matches the model) — the tests' `create_all`
schema would hide either. Mirrors migrations/env.py's autogenerate config.
"""

from __future__ import annotations

import os
import subprocess
from typing import Any

import pytest
from alembic.autogenerate import compare_metadata
from alembic.migration import MigrationContext
from sqlalchemy import Connection, text
from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine

import trip_tracker.models  # noqa: F401  -- registers every mapper on Base.metadata
from trip_tracker.models.base import Base


def _diff(connection: Connection) -> list[Any]:
    ctx = MigrationContext.configure(connection, opts={"compare_type": True})
    return list(compare_metadata(ctx, Base.metadata))


def _describe(op: Any) -> str:
    """One readable line per autogenerate directive (the raw tuples are huge)."""
    if isinstance(op, list):
        return "\n".join(_describe(o) for o in op)
    kind = op[0]
    if kind == "modify_type":
        return f"{kind} {op[2]}.{op[3]}: db={op[5]!r} model={op[6]!r}"
    if kind.endswith("_index"):
        return f"{kind} {op[1].table.name}.{op[1].name}"
    return repr(op)


def _upgrade_to_head(db_url: str) -> None:
    result = subprocess.run(
        ["uv", "run", "alembic", "upgrade", "head"],
        env=os.environ | {"DATABASE_URL": db_url},
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 0, result.stderr


@pytest.mark.asyncio
async def test_autogenerate_against_upgraded_db_is_empty(db_url: str) -> None:
    _upgrade_to_head(db_url)

    engine = create_async_engine(db_url)
    try:
        async with engine.connect() as conn:
            diff = await conn.run_sync(_diff)
    finally:
        await engine.dispose()

    assert diff == [], "schema drift between migrations and models:\n" + "\n".join(
        _describe(op) for op in diff
    )


@pytest.mark.asyncio
async def test_index_options_autogenerate_ignores(db_url: str, db_session: AsyncSession) -> None:
    """Autogenerate compares index names, columns and uniqueness, but not the
    method or the partial WHERE. Check those two by hand, on both the migrated
    schema and the models' `create_all` schema."""
    query = text(
        "SELECT indexname, indexdef FROM pg_indexes WHERE schemaname = 'public' "
        "AND indexname IN ('ix_segments_search_text', 'ix_trips_owner_dates')"
    )
    from_models = {r.indexname: r.indexdef for r in await db_session.execute(query)}
    await db_session.execute(text("DROP SCHEMA public CASCADE"))
    await db_session.execute(text("CREATE SCHEMA public"))
    await db_session.commit()
    _upgrade_to_head(db_url)
    from_migrations = {r.indexname: r.indexdef for r in await db_session.execute(query)}

    assert from_models == from_migrations
    assert "USING gin (search_text)" in from_migrations["ix_segments_search_text"]
    assert "WHERE (merged_into_id IS NULL)" in from_migrations["ix_trips_owner_dates"]
