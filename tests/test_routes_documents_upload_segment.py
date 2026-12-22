"""POST /segments/{id}/documents — segment-scoped upload: size cap, magic-byte
check, access control, create + dedup redirects."""

from __future__ import annotations

import hashlib
import io
from datetime import UTC, date, datetime
from unittest.mock import AsyncMock

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from trip_tracker.models.document import Document
from trip_tracker.models.segment import Segment
from trip_tracker.models.trip import Trip
from trip_tracker.models.trip_traveler import TripTraveler
from trip_tracker.models.user import User

PDF_BODY = b"%PDF-1.4\n%fake content for tests\n"


async def _seed(db: AsyncSession) -> tuple[User, Trip, Segment]:
    u = User(oidc_subject="useg1", email="useg1@x.com", display_name="USEG1")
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
    s = Segment(
        trip_id=t.id,
        owner_user_id=u.id,
        type="flight",
        status="confirmed",
        start_at=datetime(2026, 6, 1, 9, 0, tzinfo=UTC),
        start_tz="UTC",
        details={},
        parse_source="manual",
        parse_confidence=1.0,
    )
    db.add(s)
    await db.commit()
    return u, t, s


async def _all_docs(db: AsyncSession) -> list[Document]:
    return list((await db.execute(select(Document))).scalars().all())


@pytest.mark.asyncio
async def test_upload_to_segment_size_cap_returns_413(
    db_session: AsyncSession, authenticated_client_factory, monkeypatch
) -> None:
    monkeypatch.setenv("MAX_UPLOAD_BYTES", "32")
    u, _t, s = await _seed(db_session)
    big = PDF_BODY * 10
    assert len(big) > 32
    async with authenticated_client_factory(u) as client:
        r = await client.post(
            f"/segments/{s.id}/documents",
            files={"file": ("big.pdf", io.BytesIO(big), "application/pdf")},
        )
    assert r.status_code == 413
    assert await _all_docs(db_session) == []


@pytest.mark.asyncio
async def test_upload_to_segment_rejects_non_pdf_with_400(
    db_session: AsyncSession, authenticated_client_factory
) -> None:
    u, _t, s = await _seed(db_session)
    async with authenticated_client_factory(u) as client:
        r = await client.post(
            f"/segments/{s.id}/documents",
            # Declared as a PDF, but the magic bytes say PNG.
            files={"file": ("evil.pdf", io.BytesIO(b"\x89PNG\r\n\x1a\n"), "application/pdf")},
        )
    assert r.status_code == 400
    assert r.json() == {"detail": "not a PDF"}
    assert await _all_docs(db_session) == []


@pytest.mark.asyncio
async def test_upload_to_segment_creates_linked_document_and_redirects(
    db_session: AsyncSession, authenticated_client_factory
) -> None:
    u, t, s = await _seed(db_session)
    async with authenticated_client_factory(u) as client:
        r = await client.post(
            f"/segments/{s.id}/documents",
            files={"file": ("ticket.pdf", io.BytesIO(PDF_BODY), "application/pdf")},
        )
    assert r.status_code == 303
    assert r.headers["location"] == f"/trips/{t.id}#segment-{s.id}"
    docs = await _all_docs(db_session)
    assert len(docs) == 1
    assert docs[0].trip_id == t.id
    assert docs[0].segment_id == s.id
    assert docs[0].filename == "ticket.pdf"


@pytest.mark.asyncio
async def test_upload_to_segment_dedup_redirects_without_second_row(
    db_session: AsyncSession, authenticated_client_factory
) -> None:
    u, t, s = await _seed(db_session)
    async with authenticated_client_factory(u) as client:
        for _ in range(2):
            r = await client.post(
                f"/segments/{s.id}/documents",
                files={"file": ("ticket.pdf", io.BytesIO(PDF_BODY), "application/pdf")},
            )
            assert r.status_code == 303
            assert r.headers["location"] == f"/trips/{t.id}#segment-{s.id}"
    assert len(await _all_docs(db_session)) == 1


@pytest.mark.asyncio
async def test_upload_to_unknown_segment_returns_404(
    db_session: AsyncSession, authenticated_client_factory
) -> None:
    u, _t, _s = await _seed(db_session)
    async with authenticated_client_factory(u) as client:
        r = await client.post(
            "/segments/00000000-0000-0000-0000-000000000000/documents",
            files={"file": ("a.pdf", io.BytesIO(PDF_BODY), "application/pdf")},
        )
    assert r.status_code == 404


@pytest.mark.asyncio
async def test_upload_to_segment_requires_traveler_membership(
    db_session: AsyncSession, authenticated_client_factory
) -> None:
    _owner, _t, s = await _seed(db_session)
    other = User(oidc_subject="useg2", email="useg2@x.com", display_name="USEG2")
    db_session.add(other)
    await db_session.commit()
    async with authenticated_client_factory(other) as client:
        r = await client.post(
            f"/segments/{s.id}/documents",
            files={"file": ("a.pdf", io.BytesIO(PDF_BODY), "application/pdf")},
        )
    assert r.status_code == 404
    assert await _all_docs(db_session) == []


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
@pytest.mark.parametrize("has_trip", [False, True])
async def test_upload_to_segment_attaches_an_owned_document_only_if_it_has_no_trip(
    db_session: AsyncSession,
    authenticated_client_factory,
    monkeypatch: pytest.MonkeyPatch,
    has_trip: bool,
) -> None:
    sync = AsyncMock()
    monkeypatch.setattr("trip_tracker.routes.documents.enqueue_meili_sync", sync)
    u, t, s = await _seed(db_session)
    doc = await _own_unattached(db_session, u, "extracted")
    if has_trip:
        doc.trip_id = t.id
        await db_session.commit()
    async with authenticated_client_factory(u) as client:
        r = await client.post(
            f"/segments/{s.id}/documents",
            files={"file": ("a.pdf", io.BytesIO(PDF_BODY), "application/pdf")},
        )
    assert r.status_code == 303
    rows = (await db_session.execute(select(Document.trip_id, Document.segment_id))).all()
    assert [tuple(row) for row in rows] == [(t.id, None if has_trip else s.id)]
    assert sync.await_count == (0 if has_trip else 1)
