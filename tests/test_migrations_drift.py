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
from sqlalchemy import Connection
from sqlalchemy.ext.asyncio import create_async_engine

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


# Known drift found when this test was added (2026-12-21); not fixed here:
# - 18 x remove_index: every index is created by a migration while the models
#   deliberately omit index=True (CLAUDE.md "Alembic owns all indexes"), so a
#   bare autogenerate proposes dropping them all.
# - 7 x modify_type TEXT -> VARCHAR: documents.{filename, mime_type,
#   storage_key, extracted_text, extract_status, extract_method} and
#   expenses.notes are TEXT in the migrations but String() in the models.
# strict: once the drift is resolved this XPASSes and fails, so the marker
# has to come off and the test starts guarding against new drift.
@pytest.mark.xfail(strict=True, reason="known migration/model drift; see comment above")
@pytest.mark.asyncio
async def test_autogenerate_against_upgraded_db_is_empty(db_url: str) -> None:
    result = subprocess.run(  # noqa: ASYNC221
        ["uv", "run", "alembic", "upgrade", "head"],
        env=os.environ | {"DATABASE_URL": db_url},
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 0, result.stderr

    engine = create_async_engine(db_url)
    try:
        async with engine.connect() as conn:
            diff = await conn.run_sync(_diff)
    finally:
        await engine.dispose()

    assert diff == [], "schema drift between migrations and models:\n" + "\n".join(
        _describe(op) for op in diff
    )
