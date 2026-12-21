"""reindex_all flushes full batches mid-walk (and never does on dry run)."""

from __future__ import annotations

from datetime import UTC, date, datetime
from unittest.mock import AsyncMock, MagicMock

import pytest
from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine

from trip_tracker.models.document import Document
from trip_tracker.models.segment import Segment
from trip_tracker.models.trip import Trip
from trip_tracker.models.trip_traveler import TripTraveler
from trip_tracker.models.user import User
from trip_tracker.search.reindex import reindex_all

_NAMES = ("trips", "segments", "documents")


async def _seed_two_of_each(db: AsyncSession) -> None:
    user = User(oidc_subject="rb", email="rb@x.com", display_name="RB")
    db.add(user)
    await db.flush()
    for n in range(2):
        trip = Trip(
            title=f"T{n}",
            start_date=date(2026, 6, 1),
            end_date=date(2026, 6, 5),
            created_by=user.id,
        )
        db.add(trip)
        await db.flush()
        db.add(TripTraveler(trip_id=trip.id, user_id=user.id, role="owner"))
        db.add(
            Segment(
                trip_id=trip.id,
                owner_user_id=user.id,
                type="flight",
                status="confirmed",
                start_at=datetime(2026, 6, 1, 13, tzinfo=UTC),
                start_tz="UTC",
                parse_source="manual",
                parse_confidence=1.0,
            )
        )
        sha = f"{n}" * 64
        db.add(
            Document(
                owner_user_id=user.id,
                trip_id=trip.id,
                filename=f"d{n}.pdf",
                mime_type="application/pdf",
                size_bytes=1,
                sha256=sha,
                storage_key=f"{sha[:2]}/{sha}",
            )
        )
    await db.commit()


def _fake_meili() -> tuple[MagicMock, dict[str, MagicMock]]:
    indexes = {}
    for name in _NAMES:
        idx = MagicMock()
        idx.update_documents = AsyncMock()
        idx.update_filterable_attributes = AsyncMock()
        idx.update_sortable_attributes = AsyncMock()
        idx.update_searchable_attributes = AsyncMock()
        indexes[name] = idx
    meili = MagicMock()
    meili.delete_index = AsyncMock()
    meili.create_index = AsyncMock()
    meili.index = MagicMock(side_effect=indexes.__getitem__)
    return meili, indexes


@pytest.mark.asyncio
async def test_full_batches_flush_during_walk(db_url: str, db_session: AsyncSession) -> None:
    await _seed_two_of_each(db_session)
    meili, indexes = _fake_meili()

    engine = create_async_engine(db_url)
    try:
        counts = await reindex_all(engine, meili, batch_size=1)
    finally:
        await engine.dispose()

    assert counts == {"trips": 2, "segments": 2, "documents": 2}
    for name in _NAMES:
        calls = indexes[name].update_documents.await_args_list
        # batch_size=1: one upsert per row, no trailing partial batch.
        assert [len(c.args[0]) for c in calls] == [1, 1], name


@pytest.mark.asyncio
async def test_dry_run_with_full_batches_writes_nothing(
    db_url: str, db_session: AsyncSession
) -> None:
    await _seed_two_of_each(db_session)
    meili, indexes = _fake_meili()

    engine = create_async_engine(db_url)
    try:
        await reindex_all(engine, meili, batch_size=1, dry_run=True)
    finally:
        await engine.dispose()

    meili.delete_index.assert_not_awaited()
    for name in _NAMES:
        indexes[name].update_documents.assert_not_awaited()
