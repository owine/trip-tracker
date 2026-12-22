"""POST /trips/{id}/documents — manual upload + dedup + size cap."""

from __future__ import annotations

import hashlib
import io
from datetime import date
from unittest.mock import AsyncMock

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from trip_tracker.models.document import Document
from trip_tracker.models.trip import Trip
from trip_tracker.models.trip_traveler import TripTraveler
from trip_tracker.models.user import User

PDF_BODY = b"%PDF-1.4\n%fake content for tests\n"


async def _seed(db: AsyncSession) -> tuple[User, Trip]:
    u = User(oidc_subject="up1", email="up1@x.com", display_name="UP1")
    db.add(u)
    await db.flush()
    t = Trip(
        title="T",
        start_date=date(2026, 6, 1),
        end_date=date(2026, 6, 2),
        created_by=u.id,
    )
    db.add(t)
    await db.flush()
    db.add(TripTraveler(trip_id=t.id, user_id=u.id, role="owner"))
    await db.commit()
    return u, t


@pytest.mark.asyncio
async def test_upload_to_trip_creates_document(
    db_session: AsyncSession, authenticated_client_factory
) -> None:
    u, t = await _seed(db_session)
    async with authenticated_client_factory(u) as client:
        r = await client.post(
            f"/trips/{t.id}/documents",
            files={"file": ("boarding-pass.pdf", io.BytesIO(PDF_BODY), "application/pdf")},
        )
    assert r.status_code in (200, 303)
    docs = (
        (await db_session.execute(select(Document).where(Document.trip_id == t.id))).scalars().all()
    )
    assert len(docs) == 1
    assert docs[0].filename == "boarding-pass.pdf"
    assert docs[0].extract_status == "pending"
    assert docs[0].mime_type == "application/pdf"


@pytest.mark.asyncio
async def test_upload_dedup_returns_303_on_second_upload(
    db_session: AsyncSession, authenticated_client_factory
) -> None:
    u, t = await _seed(db_session)
    async with authenticated_client_factory(u) as client:
        r1 = await client.post(
            f"/trips/{t.id}/documents",
            files={"file": ("a.pdf", io.BytesIO(PDF_BODY), "application/pdf")},
        )
        assert r1.status_code in (200, 303)
        r2 = await client.post(
            f"/trips/{t.id}/documents",
            files={"file": ("a.pdf", io.BytesIO(PDF_BODY), "application/pdf")},
        )
        assert r2.status_code == 303

    docs = (await db_session.execute(select(Document))).scalars().all()
    assert len(docs) == 1


@pytest.mark.asyncio
async def test_upload_rejects_non_pdf(
    db_session: AsyncSession, authenticated_client_factory
) -> None:
    u, t = await _seed(db_session)
    async with authenticated_client_factory(u) as client:
        r = await client.post(
            f"/trips/{t.id}/documents",
            files={"file": ("evil.png", io.BytesIO(b"\x89PNG\r\n"), "application/pdf")},
        )
    assert r.status_code == 400


@pytest.mark.asyncio
async def test_upload_size_cap_returns_413(
    db_session: AsyncSession, authenticated_client_factory, monkeypatch
) -> None:
    monkeypatch.setenv("MAX_UPLOAD_BYTES", "32")
    u, t = await _seed(db_session)
    big = PDF_BODY * 10
    async with authenticated_client_factory(u) as client:
        r = await client.post(
            f"/trips/{t.id}/documents",
            files={"file": ("big.pdf", io.BytesIO(big), "application/pdf")},
        )
    assert r.status_code == 413


@pytest.mark.asyncio
async def test_upload_requires_traveler_membership(
    db_session: AsyncSession, authenticated_client_factory
) -> None:
    _owner, t = await _seed(db_session)
    other = User(oidc_subject="up2", email="up2@x.com", display_name="UP2")
    db_session.add(other)
    await db_session.commit()
    async with authenticated_client_factory(other) as client:
        r = await client.post(
            f"/trips/{t.id}/documents",
            files={"file": ("a.pdf", io.BytesIO(PDF_BODY), "application/pdf")},
        )
    assert r.status_code in (403, 404)


async def _own_unattached(db: AsyncSession, user: User, status: str) -> Document:
    """The user's copy of PDF_BODY as an email that matched no trip leaves it."""
    sha = hashlib.sha256(PDF_BODY).hexdigest()
    doc = Document(
        owner_user_id=user.id,
        filename="Electronic_ticket.pdf",
        mime_type="application/pdf",
        size_bytes=len(PDF_BODY),
        sha256=sha,
        storage_key=f"{sha[:2]}/{sha}",
        extract_status=status,
    )
    db.add(doc)
    await db.commit()
    return doc


@pytest.mark.asyncio
@pytest.mark.parametrize("status", ["pending", "extracted"])
async def test_upload_attaches_an_owned_document_that_has_no_trip(
    db_session: AsyncSession,
    authenticated_client_factory,
    monkeypatch: pytest.MonkeyPatch,
    status: str,
) -> None:
    sync = AsyncMock()
    monkeypatch.setattr("trip_tracker.routes.documents.enqueue_meili_sync", sync)
    u, t = await _seed(db_session)
    doc = await _own_unattached(db_session, u, status)
    async with authenticated_client_factory(u) as client:
        r = await client.post(
            f"/trips/{t.id}/documents",
            files={"file": ("a.pdf", io.BytesIO(PDF_BODY), "application/pdf")},
        )
    assert r.status_code == 303
    rows = (
        await db_session.execute(select(Document.id, Document.trip_id, Document.segment_id))
    ).all()
    assert [tuple(row) for row in rows] == [(doc.id, t.id, None)]
    # A pending document is indexed when its extraction finishes.
    synced = [c.kwargs for c in sync.await_args_list]
    expected = [{"entity": "document", "entity_id": doc.id}]
    assert synced == (expected if status == "extracted" else [])


@pytest.mark.asyncio
async def test_upload_leaves_an_owned_document_on_its_own_trip(
    db_session: AsyncSession, authenticated_client_factory, monkeypatch: pytest.MonkeyPatch
) -> None:
    sync = AsyncMock()
    monkeypatch.setattr("trip_tracker.routes.documents.enqueue_meili_sync", sync)
    u, t = await _seed(db_session)
    other = Trip(
        title="Other", start_date=date(2026, 7, 1), end_date=date(2026, 7, 2), created_by=u.id
    )
    db_session.add(other)
    doc = await _own_unattached(db_session, u, "extracted")
    doc.trip_id = other.id
    await db_session.commit()
    async with authenticated_client_factory(u) as client:
        r = await client.post(
            f"/trips/{t.id}/documents",
            files={"file": ("a.pdf", io.BytesIO(PDF_BODY), "application/pdf")},
        )
    assert r.status_code == 303
    assert (await db_session.execute(select(Document.trip_id))).scalars().all() == [other.id]
    sync.assert_not_awaited()
