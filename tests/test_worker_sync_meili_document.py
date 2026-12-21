"""sync_meili saq task: the ``document`` entity branch, unknown entities, and the
trip-delete / segment-upsert branches not hit by test_search_sync_task.py."""

from __future__ import annotations

import uuid
from collections.abc import AsyncIterator
from datetime import UTC, date, datetime
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import pytest
import pytest_asyncio
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, create_async_engine

from trip_tracker.config import Settings
from trip_tracker.models.document import Document
from trip_tracker.models.segment import Segment
from trip_tracker.models.trip import Trip
from trip_tracker.models.trip_traveler import TripTraveler
from trip_tracker.models.user import User
from trip_tracker.search.client import MeiliClientProtocol


@pytest_asyncio.fixture
async def engine(db_url: str) -> AsyncIterator[AsyncEngine]:
    eng = create_async_engine(db_url)
    yield eng
    await eng.dispose()


def _fake_meili() -> tuple[MagicMock, MagicMock]:
    fake_index = MagicMock()
    fake_index.update_documents = AsyncMock()
    fake_index.delete_document = AsyncMock()
    fake_meili = MagicMock(spec=MeiliClientProtocol)
    fake_meili.index = MagicMock(return_value=fake_index)
    return fake_meili, fake_index


def _ctx(engine: AsyncEngine, meili: MagicMock) -> dict[str, Any]:
    return {"settings": Settings(), "engine": engine, "meili": meili}


async def _seed_user(db: AsyncSession, sub: str) -> User:
    u = User(oidc_subject=sub, email=f"{sub}@x.com", display_name=sub.upper())
    db.add(u)
    await db.flush()
    return u


def _doc(owner: User, *, trip_id: uuid.UUID | None, sha: str) -> Document:
    return Document(
        owner_user_id=owner.id,
        trip_id=trip_id,
        filename="boarding-pass.pdf",
        mime_type="application/pdf",
        size_bytes=123,
        sha256=sha,
        storage_key=f"{sha[:2]}/{sha}.pdf",
        extracted_text="AF 11 JFK CDG",
    )


@pytest.mark.asyncio
async def test_sync_meili_upserts_existing_trip_document(
    engine: AsyncEngine, db_session: AsyncSession
) -> None:
    from trip_tracker.worker import sync_meili

    owner = await _seed_user(db_session, "smd1")
    companion = await _seed_user(db_session, "smd2")
    trip = Trip(
        title="T", start_date=date(2026, 6, 1), end_date=date(2026, 6, 2), created_by=owner.id
    )
    db_session.add(trip)
    await db_session.flush()
    db_session.add(TripTraveler(trip_id=trip.id, user_id=owner.id, role="owner"))
    db_session.add(TripTraveler(trip_id=trip.id, user_id=companion.id, role="companion"))
    doc = _doc(owner, trip_id=trip.id, sha="a" * 64)
    db_session.add(doc)
    await db_session.commit()

    meili, index = _fake_meili()
    await sync_meili(_ctx(engine, meili), entity="document", entity_id=str(doc.id))

    meili.index.assert_called_with("documents")
    index.delete_document.assert_not_called()
    index.update_documents.assert_awaited_once()
    [payload] = index.update_documents.call_args[0][0]
    assert payload["id"] == str(doc.id)
    assert payload["owner_user_id"] == str(owner.id)
    assert payload["trip_id"] == str(trip.id)
    assert payload["segment_id"] is None
    assert sorted(payload["traveler_ids"]) == sorted([str(owner.id), str(companion.id)])
    assert payload["filename"] == "boarding-pass.pdf"
    assert payload["extracted_text"] == "AF 11 JFK CDG"
    assert payload["mime_type"] == "application/pdf"
    assert payload["created_at_unix"] == int(doc.created_at.timestamp())


@pytest.mark.asyncio
async def test_sync_meili_upserts_orphan_document_visible_to_owner_only(
    engine: AsyncEngine, db_session: AsyncSession
) -> None:
    from trip_tracker.worker import sync_meili

    owner = await _seed_user(db_session, "smd3")
    doc = _doc(owner, trip_id=None, sha="b" * 64)
    db_session.add(doc)
    await db_session.commit()

    meili, index = _fake_meili()
    await sync_meili(_ctx(engine, meili), entity="document", entity_id=str(doc.id))

    meili.index.assert_called_with("documents")
    [payload] = index.update_documents.call_args[0][0]
    assert payload["trip_id"] is None
    assert payload["traveler_ids"] == [str(owner.id)]


@pytest.mark.asyncio
async def test_sync_meili_deletes_missing_document(
    engine: AsyncEngine, db_session: AsyncSession
) -> None:
    from trip_tracker.worker import sync_meili

    meili, index = _fake_meili()
    bogus = str(uuid.uuid4())
    await sync_meili(_ctx(engine, meili), entity="document", entity_id=bogus)

    meili.index.assert_called_with("documents")
    index.delete_document.assert_awaited_once_with(bogus)
    index.update_documents.assert_not_called()


@pytest.mark.asyncio
async def test_sync_meili_unknown_entity_raises(engine: AsyncEngine) -> None:
    from trip_tracker.worker import sync_meili

    meili, index = _fake_meili()
    with pytest.raises(ValueError, match=r"^unknown entity: expense$"):
        await sync_meili(_ctx(engine, meili), entity="expense", entity_id=str(uuid.uuid4()))

    meili.index.assert_not_called()
    index.update_documents.assert_not_called()
    index.delete_document.assert_not_called()


@pytest.mark.asyncio
async def test_sync_meili_rejects_non_uuid_entity_id(engine: AsyncEngine) -> None:
    """The id is parsed before dispatch, so a malformed id fails fast."""
    from trip_tracker.worker import sync_meili

    meili, _index = _fake_meili()
    with pytest.raises(ValueError, match="badly formed hexadecimal UUID string"):
        await sync_meili(_ctx(engine, meili), entity="document", entity_id="not-a-uuid")
    meili.index.assert_not_called()


@pytest.mark.asyncio
async def test_sync_meili_deletes_missing_trip(
    engine: AsyncEngine, db_session: AsyncSession
) -> None:
    from trip_tracker.worker import sync_meili

    meili, index = _fake_meili()
    bogus = uuid.uuid4()
    await sync_meili(_ctx(engine, meili), entity="trip", entity_id=str(bogus))

    meili.index.assert_called_with("trips")
    index.delete_document.assert_awaited_once_with(str(bogus))
    index.update_documents.assert_not_called()


@pytest.mark.asyncio
async def test_sync_meili_upserts_existing_segment(
    engine: AsyncEngine, db_session: AsyncSession
) -> None:
    from trip_tracker.worker import sync_meili

    owner = await _seed_user(db_session, "smd4")
    trip = Trip(
        title="T", start_date=date(2026, 6, 1), end_date=date(2026, 6, 2), created_by=owner.id
    )
    db_session.add(trip)
    await db_session.flush()
    db_session.add(TripTraveler(trip_id=trip.id, user_id=owner.id, role="owner"))
    seg = Segment(
        trip_id=trip.id,
        owner_user_id=owner.id,
        type="flight",
        status="confirmed",
        provider="Air France",
        start_at=datetime(2026, 6, 1, 9, 0, tzinfo=UTC),
        start_tz="UTC",
        details={},
        parse_source="manual",
        parse_confidence=1.0,
    )
    db_session.add(seg)
    await db_session.commit()

    meili, index = _fake_meili()
    await sync_meili(_ctx(engine, meili), entity="segment", entity_id=str(seg.id))

    meili.index.assert_called_with("segments")
    index.delete_document.assert_not_called()
    [payload] = index.update_documents.call_args[0][0]
    assert payload["id"] == str(seg.id)
    assert payload["trip_id"] == str(trip.id)
    assert payload["traveler_ids"] == [str(owner.id)]
    assert payload["provider"] == "Air France"
