"""Orphan sweep: stored files no committed Document row references (documents/sweep.py)."""

from __future__ import annotations

import hashlib
import logging
import os
import time
from collections.abc import AsyncIterator
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock

import pytest
import pytest_asyncio
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine

from trip_tracker.config import Settings
from trip_tracker.documents import sweep
from trip_tracker.documents.storage import LocalFsStorage
from trip_tracker.documents.sweep import sweep_orphan_files
from trip_tracker.models.document import Document
from trip_tracker.models.forwarding_alias import ForwardingAlias
from trip_tracker.models.raw_email import RawEmail
from trip_tracker.models.segment import Segment
from trip_tracker.models.trip import Trip
from trip_tracker.models.trip_traveler import TripTraveler
from trip_tracker.models.user import User

_PDF = b"%PDF-1.4\n%test document\n%%EOF\n"
_PAST_GRACE = timedelta(hours=2)


@pytest.fixture
def storage() -> LocalFsStorage:
    """The directory the app under test uses, too."""
    return LocalFsStorage(Settings().documents_dir)


@pytest_asyncio.fixture
async def ctx(db_url: str, storage: LocalFsStorage) -> AsyncIterator[dict[str, Any]]:
    engine = create_async_engine(db_url)
    yield {"engine": engine, "storage": storage}
    await engine.dispose()


def _path(storage: LocalFsStorage, key: str) -> Path:
    return Path(storage.absolute_path(key))


def _exists(storage: LocalFsStorage, key: str) -> bool:
    return _path(storage, key).exists()


def _age(storage: LocalFsStorage, key: str, by: timedelta) -> None:
    stamp = time.time() - by.total_seconds()
    os.utime(_path(storage, key), (stamp, stamp))


async def _put(storage: LocalFsStorage, content: bytes = _PDF) -> str:
    return await storage.put(hashlib.sha256(content).hexdigest(), content)


async def _user(db: AsyncSession, sub: str) -> User:
    u = User(oidc_subject=sub, email=f"{sub}@x.com", display_name=sub)
    db.add(u)
    await db.flush()
    return u


async def _trip(db: AsyncSession, owner: User, **kw: Any) -> Trip:
    t = Trip(
        title="T",
        start_date=date(2026, 1, 1),
        end_date=date(2026, 1, 2),
        created_by=owner.id,
        **kw,
    )
    db.add(t)
    await db.flush()
    db.add(TripTraveler(trip_id=t.id, user_id=owner.id, role="owner"))
    await db.flush()
    return t


def _doc(owner: User, key: str, trip: Trip | None = None) -> Document:
    return Document(
        owner_user_id=owner.id,
        trip_id=trip.id if trip else None,
        filename="itinerary.pdf",
        mime_type="application/pdf",
        size_bytes=len(_PDF),
        sha256=key.split("/")[1],
        storage_key=key,
    )


async def _doc_count(db: AsyncSession) -> int:
    return (await db.execute(select(func.count()).select_from(Document))).scalar_one()


@pytest.mark.asyncio
async def test_deleted_documents_file_is_swept(
    db_session, authenticated_client_factory, ctx, storage
) -> None:
    u = await _user(db_session, "sw-doc")
    key = await _put(storage)
    d = _doc(u, key)
    db_session.add(d)
    await db_session.commit()

    async with authenticated_client_factory(u) as client:
        r = await client.delete(f"/documents/{d.id}")
    assert r.status_code == 204
    assert _exists(storage, key), "the request itself must not touch the file"

    _age(storage, key, _PAST_GRACE)
    await sweep_orphan_files(ctx)
    assert not _exists(storage, key)


@pytest.mark.asyncio
async def test_deleted_trips_files_are_swept(
    db_session, authenticated_client_factory, ctx, storage
) -> None:
    """The rows go through ON DELETE CASCADE, which the ORM never sees."""
    u = await _user(db_session, "sw-trip")
    t = await _trip(db_session, u)
    key = await _put(storage)
    db_session.add(_doc(u, key, t))
    await db_session.commit()

    async with authenticated_client_factory(u) as client:
        r = await client.post(f"/trips/{t.id}/delete")
    assert r.status_code == 303
    assert await _doc_count(db_session) == 0

    _age(storage, key, _PAST_GRACE)
    await sweep_orphan_files(ctx)
    assert not _exists(storage, key)


@pytest.mark.asyncio
async def test_purged_merged_trips_files_are_swept(db_session, ctx, storage) -> None:
    from trip_tracker.worker import purge_merged_trips

    u = await _user(db_session, "sw-purge")
    target = await _trip(db_session, u)
    merged = await _trip(
        db_session, u, merged_into_id=target.id, merged_at=datetime.now(UTC) - timedelta(days=8)
    )
    key = await _put(storage)
    db_session.add(_doc(u, key, merged))
    await db_session.commit()

    await purge_merged_trips(ctx)
    assert await _doc_count(db_session) == 0

    _age(storage, key, _PAST_GRACE)
    await sweep_orphan_files(ctx)
    assert not _exists(storage, key)


@pytest.mark.asyncio
async def test_inbox_emptied_trips_files_are_swept(
    db_session, authenticated_client_factory, ctx, storage
) -> None:
    """Confirming an email into another trip deletes the trip it leaves empty."""
    u = await _user(db_session, "sw-inbox")
    emptied, target = await _trip(db_session, u), await _trip(db_session, u)
    db_session.add(ForwardingAlias(local_part="x", user_id=u.id))
    raw = RawEmail(
        to_address="x@trips.example.com",
        from_address="noreply@example.com",
        message_id="<sw-inbox@x>",
        mime_blob=b"",
        headers={},
        parse_status="review",
    )
    db_session.add(raw)
    await db_session.flush()
    db_session.add(
        Segment(
            trip_id=emptied.id,
            owner_user_id=u.id,
            type="activity",
            start_at=datetime(2026, 1, 1, tzinfo=UTC),
            start_tz="UTC",
            parse_source="manual",
            parse_confidence=1.0,
            raw_email_id=raw.id,
        )
    )
    key = await _put(storage)
    db_session.add(_doc(u, key, emptied))
    await db_session.commit()

    async with authenticated_client_factory(u) as client:
        r = await client.post(f"/inbox/{raw.id}/confirm?target_trip={target.id}")
    assert r.status_code < 400
    assert await _doc_count(db_session) == 0

    _age(storage, key, _PAST_GRACE)
    await sweep_orphan_files(ctx)
    assert not _exists(storage, key)


@pytest.mark.asyncio
async def test_file_shared_with_another_users_document_is_kept(
    db_session, authenticated_client_factory, ctx, storage
) -> None:
    """Storage is content-addressed across users: the same PDF forwarded by two
    travelers is one file under two Document rows."""
    alice, bob = await _user(db_session, "sw-alice"), await _user(db_session, "sw-bob")
    key = await _put(storage)
    alice_doc = _doc(alice, key)
    db_session.add_all([alice_doc, _doc(bob, key)])
    await db_session.commit()

    async with authenticated_client_factory(alice) as client:
        r = await client.delete(f"/documents/{alice_doc.id}")
    assert r.status_code == 204

    _age(storage, key, _PAST_GRACE)
    await sweep_orphan_files(ctx)
    assert _exists(storage, key)


@pytest.mark.asyncio
async def test_reuploaded_shared_file_survives_until_its_row_commits(
    db_session, ctx, storage
) -> None:
    """An uncommitted row is invisible to the sweep, so the refreshed
    modification time is what protects the file."""
    bob = await _user(db_session, "sw-reup")
    await db_session.commit()
    key = await _put(storage)
    _age(storage, key, _PAST_GRACE)

    db_session.add(_doc(bob, key))
    await db_session.flush()
    await _put(storage)
    await sweep_orphan_files(ctx)
    await db_session.commit()

    assert _exists(storage, key)


@pytest.mark.asyncio
async def test_file_reused_while_the_sweep_runs_is_kept(
    db_session, ctx, storage, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The modification time is checked again right before the delete, not only
    in the listing taken at the start."""
    key = await _put(storage)
    _age(storage, key, _PAST_GRACE)
    list_files = storage.list_files

    async def _list_then_reupload() -> dict[str, datetime]:
        listing = await list_files()
        await _put(storage)
        return listing

    monkeypatch.setattr(storage, "list_files", _list_then_reupload)
    await sweep_orphan_files(ctx)
    assert _exists(storage, key)


@pytest.mark.asyncio
async def test_orphan_within_grace_period_is_kept(db_session, ctx, storage) -> None:
    key = await _put(storage)
    _age(storage, key, timedelta(minutes=55))
    await sweep_orphan_files(ctx)
    assert _exists(storage, key)


@pytest.mark.asyncio
async def test_failed_delete_is_logged_and_the_sweep_continues(
    db_session, ctx, storage, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    keys = [await _put(storage, c) for c in (b"a", b"b", b"c")]
    for key in keys:
        _age(storage, key, _PAST_GRACE)
    delete = storage.delete
    monkeypatch.setattr(storage, "delete", AsyncMock(side_effect=[OSError("disk on fire"), 1, 2]))
    failing = storage.delete

    with caplog.at_level(logging.INFO, logger=sweep.__name__):
        await sweep_orphan_files(ctx)

    assert failing.await_count == 3
    assert "disk on fire" in caplog.text
    assert "deleted=2 failed=1" in caplog.text

    monkeypatch.setattr(storage, "delete", delete)
    await sweep_orphan_files(ctx)
    assert not any(_exists(storage, key) for key in keys)


def test_worker_runs_the_sweep_hourly() -> None:
    from trip_tracker.worker import settings

    [job] = [j for j in settings["cron_jobs"] if j.function is sweep_orphan_files]
    assert job.cron == "30 * * * *"
    # saq's default is 10 s, too short for a large documents directory.
    assert job.timeout == 300
    assert sweep_orphan_files in settings["functions"]
