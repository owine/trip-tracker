"""Tests for POST /inbox/{raw_id}/confirm?target_trip=<uuid> (C4)."""

from __future__ import annotations

import html
import re
import uuid
from datetime import UTC, date, datetime, timedelta
from unittest.mock import AsyncMock, MagicMock, patch

import httpx
import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from trip_tracker.app import create_app
from trip_tracker.auth.session import SessionPayload, encode_session
from trip_tracker.config import Settings
from trip_tracker.models.document import Document
from trip_tracker.models.expense import Expense
from trip_tracker.models.forwarding_alias import ForwardingAlias
from trip_tracker.models.raw_email import RawEmail
from trip_tracker.models.segment import Segment
from trip_tracker.models.trip import Trip
from trip_tracker.models.trip_traveler import TripTraveler
from trip_tracker.models.user import User
from trip_tracker.routes.inbox import _one_old_per_leg

# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _cookie(user: User, settings: Settings) -> dict[str, str]:
    return {
        "tt_session": encode_session(
            SessionPayload(user_id=user.id, oidc_subject=user.oidc_subject),
            secret=settings.session_secret.get_secret_value(),
            max_age=3600,
        )
    }


_MIME = (
    b"Subject: Test\r\nFrom: x@y.com\r\nTo: oliver@trips.example.com\r\n"
    b"Content-Type: text/plain\r\n\r\nbody\r\n"
)


async def _make_user(
    db: AsyncSession,
    *,
    oidc: str = "u1",
    email: str = "u1@x.com",
    name: str = "User1",
    alias: str = "oliver",
) -> User:
    """Create a user with a forwarding alias."""
    user = User(oidc_subject=oidc, email=email, display_name=name, home_currency="USD")
    db.add(user)
    await db.flush()
    db.add(ForwardingAlias(local_part=alias, user_id=user.id))
    await db.flush()
    return user


async def _make_raw(db: AsyncSession, *, parse_status: str = "review") -> RawEmail:
    raw = RawEmail(
        id=uuid.uuid4(),
        received_at=datetime.now(tz=UTC),
        to_address="oliver@trips.example.com",
        from_address="x@y.com",
        subject="Test",
        message_id=f"<{uuid.uuid4()}@x>",
        mime_blob=_MIME,
        headers={},
        parse_status=parse_status,
    )
    db.add(raw)
    await db.flush()
    return raw


async def _make_trip(
    db: AsyncSession,
    *,
    user: User,
    title: str = "Trip",
    start: datetime,
    end: datetime,
    merged_into_id: uuid.UUID | None = None,
) -> Trip:
    trip = Trip(
        title=title,
        start_date=start.date(),
        end_date=end.date(),
        created_by=user.id,
        merged_into_id=merged_into_id,
    )
    db.add(trip)
    await db.flush()
    db.add(TripTraveler(trip_id=trip.id, user_id=user.id, role="owner"))
    await db.flush()
    return trip


async def _make_segment(
    db: AsyncSession,
    *,
    user: User,
    trip: Trip,
    raw: RawEmail,
    start: datetime | None = None,
    end: datetime | None = None,
) -> Segment:
    seg = Segment(
        trip_id=trip.id,
        owner_user_id=user.id,
        type="flight",
        status="confirmed",
        start_at=start or datetime(2026, 6, 1, 10, tzinfo=UTC),
        start_tz="UTC",
        end_at=end,
        parse_source="llm:haiku-4-5",
        parse_confidence=0.85,
        raw_email_id=raw.id,
    )
    db.add(seg)
    await db.flush()
    return seg


def _mock_redis(monkeypatch: pytest.MonkeyPatch) -> MagicMock:
    """Patch AsyncRedis in inbox routes so confirm doesn't need real Redis."""
    fake_redis = MagicMock()
    fake_redis.get = AsyncMock(return_value=None)
    fake_redis.set = AsyncMock()
    fake_redis.aclose = AsyncMock()
    monkeypatch.setattr(
        "trip_tracker.routes.inbox.AsyncRedis",
        MagicMock(from_url=MagicMock(return_value=fake_redis)),
    )
    return fake_redis


# ---------------------------------------------------------------------------
# Tests
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_confirm_with_target_trip_reassigns_segments(
    db_url: str, monkeypatch: pytest.MonkeyPatch, db_session: AsyncSession
) -> None:
    """Happy path: segments move from auto-trip B to target trip A; B is deleted."""
    monkeypatch.setenv("DATABASE_URL", db_url)
    settings = Settings()

    user = await _make_user(db_session)
    raw = await _make_raw(db_session)

    # Trip A: the user's pre-existing trip (target).
    trip_a = await _make_trip(
        db_session,
        user=user,
        title="Trip A",
        start=datetime(2026, 5, 1),
        end=datetime(2026, 5, 10),
    )
    # Trip B: auto-created by parse worker; currently holds raw's segments.
    trip_b = await _make_trip(
        db_session,
        user=user,
        title="Auto-trip B",
        start=datetime(2026, 6, 1),
        end=datetime(2026, 6, 5),
    )

    seg1 = await _make_segment(db_session, user=user, trip=trip_b, raw=raw)
    seg2 = await _make_segment(
        db_session,
        user=user,
        trip=trip_b,
        raw=raw,
        start=datetime(2026, 6, 3, 14, tzinfo=UTC),
    )
    await db_session.commit()

    _mock_redis(monkeypatch)
    with patch("trip_tracker.routes.inbox.enqueue_meili_sync", new=AsyncMock()):
        app = create_app(settings=settings)
        transport = httpx.ASGITransport(app=app)
        async with (
            app.router.lifespan_context(app),
            httpx.AsyncClient(
                transport=transport,
                base_url="http://test",
                cookies=_cookie(user, settings),
            ) as c,
        ):
            r = await c.post(
                f"/inbox/{raw.id}/confirm?target_trip={trip_a.id}",
                follow_redirects=False,
            )

    assert r.status_code == 303

    # Segments moved to trip A.
    await db_session.refresh(seg1)
    await db_session.refresh(seg2)
    assert seg1.trip_id == trip_a.id
    assert seg2.trip_id == trip_a.id

    # Auto-trip B is gone (was empty after reassignment).
    deleted_b = (
        await db_session.execute(select(Trip).where(Trip.id == trip_b.id))
    ).scalar_one_or_none()
    assert deleted_b is None, "Auto-trip B should have been deleted (now empty)"

    # Raw email marked parsed.
    await db_session.refresh(raw)
    assert raw.parse_status == "parsed"


@pytest.mark.asyncio
async def test_confirm_with_target_trip_widens_target_dates(
    db_url: str, monkeypatch: pytest.MonkeyPatch, db_session: AsyncSession
) -> None:
    """Target trip A's date range is widened to include the moved segments' dates."""
    monkeypatch.setenv("DATABASE_URL", db_url)
    settings = Settings()

    user = await _make_user(db_session)
    raw = await _make_raw(db_session)

    # Trip A: narrow date range May 1-10.
    trip_a = await _make_trip(
        db_session,
        user=user,
        title="Trip A",
        start=datetime(2026, 5, 1),
        end=datetime(2026, 5, 10),
    )
    # Trip B: segments are in June (outside trip A's range).
    trip_b = await _make_trip(
        db_session,
        user=user,
        title="Auto-trip B",
        start=datetime(2026, 6, 1),
        end=datetime(2026, 6, 5),
    )
    # Segment: June 15, end June 20.
    await _make_segment(
        db_session,
        user=user,
        trip=trip_b,
        raw=raw,
        start=datetime(2026, 6, 15, 8, tzinfo=UTC),
        end=datetime(2026, 6, 20, 18, tzinfo=UTC),
    )
    await db_session.commit()

    _mock_redis(monkeypatch)
    with patch("trip_tracker.routes.inbox.enqueue_meili_sync", new=AsyncMock()):
        app = create_app(settings=settings)
        transport = httpx.ASGITransport(app=app)
        async with (
            app.router.lifespan_context(app),
            httpx.AsyncClient(
                transport=transport,
                base_url="http://test",
                cookies=_cookie(user, settings),
            ) as c,
        ):
            r = await c.post(
                f"/inbox/{raw.id}/confirm?target_trip={trip_a.id}",
                follow_redirects=False,
            )

    assert r.status_code == 303

    await db_session.refresh(trip_a)
    # start_date should stay May 1 (segment starts later).
    assert trip_a.start_date.month == 5
    assert trip_a.start_date.day == 1
    # end_date should have been extended to June 20 (segment end).
    assert trip_a.end_date.month == 6
    assert trip_a.end_date.day == 20


@pytest.mark.asyncio
async def test_confirm_with_target_trip_404_on_nonexistent(
    db_url: str, monkeypatch: pytest.MonkeyPatch, db_session: AsyncSession
) -> None:
    """Passing a random UUID as target_trip that doesn't exist returns 404.

    The raw email and its segments are left untouched (no side effects on error).
    """
    monkeypatch.setenv("DATABASE_URL", db_url)
    settings = Settings()

    user = await _make_user(db_session)
    raw = await _make_raw(db_session, parse_status="review")
    trip_b = await _make_trip(
        db_session,
        user=user,
        title="Auto-trip B",
        start=datetime(2026, 6, 1),
        end=datetime(2026, 6, 5),
    )
    seg = await _make_segment(db_session, user=user, trip=trip_b, raw=raw)
    await db_session.commit()

    nonexistent_id = uuid.uuid4()

    _mock_redis(monkeypatch)
    app = create_app(settings=settings)
    transport = httpx.ASGITransport(app=app)
    async with (
        app.router.lifespan_context(app),
        httpx.AsyncClient(
            transport=transport,
            base_url="http://test",
            cookies=_cookie(user, settings),
        ) as c,
    ):
        r = await c.post(
            f"/inbox/{raw.id}/confirm?target_trip={nonexistent_id}",
            follow_redirects=False,
        )

    assert r.status_code == 404
    # Segment still in trip B (nothing changed).
    await db_session.refresh(seg)
    assert seg.trip_id == trip_b.id


@pytest.mark.asyncio
async def test_confirm_with_target_trip_403_on_non_owner(
    db_url: str, monkeypatch: pytest.MonkeyPatch, db_session: AsyncSession
) -> None:
    """User B tries to confirm raw_email → target=trip owned by user A: 403."""
    monkeypatch.setenv("DATABASE_URL", db_url)
    settings = Settings()

    # User A owns trip A.
    user_a = await _make_user(db_session, oidc="ua", email="ua@x.com", name="UA", alias="oliver")
    trip_a = await _make_trip(
        db_session,
        user=user_a,
        title="Trip A",
        start=datetime(2026, 5, 1),
        end=datetime(2026, 5, 10),
    )
    # User B owns the raw_email (different alias).
    user_b = await _make_user(db_session, oidc="ub", email="ub@x.com", name="UB", alias="oliver2")
    raw_b = RawEmail(
        id=uuid.uuid4(),
        received_at=datetime.now(tz=UTC),
        to_address="oliver2@trips.example.com",
        from_address="x@y.com",
        subject="B's email",
        message_id=f"<{uuid.uuid4()}@x>",
        mime_blob=_MIME,
        headers={},
        parse_status="review",
    )
    db_session.add(raw_b)
    trip_b = await _make_trip(
        db_session,
        user=user_b,
        title="Auto-trip B",
        start=datetime(2026, 6, 1),
        end=datetime(2026, 6, 5),
    )
    await _make_segment(db_session, user=user_b, trip=trip_b, raw=raw_b)
    await db_session.commit()

    _mock_redis(monkeypatch)
    app = create_app(settings=settings)
    transport = httpx.ASGITransport(app=app)
    async with (
        app.router.lifespan_context(app),
        httpx.AsyncClient(
            transport=transport,
            base_url="http://test",
            cookies=_cookie(user_b, settings),
        ) as c,
    ):
        r = await c.post(
            f"/inbox/{raw_b.id}/confirm?target_trip={trip_a.id}",
            follow_redirects=False,
        )

    assert r.status_code == 403


@pytest.mark.asyncio
async def test_confirm_with_target_trip_400_on_soft_deleted(
    db_url: str, monkeypatch: pytest.MonkeyPatch, db_session: AsyncSession
) -> None:
    """Targeting a soft-deleted (merged) trip returns 400."""
    monkeypatch.setenv("DATABASE_URL", db_url)
    settings = Settings()

    user = await _make_user(db_session)
    raw = await _make_raw(db_session)

    # Trip A: create a second trip to satisfy the FK for merged_into_id.
    trip_survivor = await _make_trip(
        db_session,
        user=user,
        title="Survivor",
        start=datetime(2026, 4, 1),
        end=datetime(2026, 4, 5),
    )
    # Trip A: soft-deleted (merged into survivor).
    trip_a = await _make_trip(
        db_session,
        user=user,
        title="Merged Trip A",
        start=datetime(2026, 5, 1),
        end=datetime(2026, 5, 10),
        merged_into_id=trip_survivor.id,
    )
    trip_b = await _make_trip(
        db_session,
        user=user,
        title="Auto-trip B",
        start=datetime(2026, 6, 1),
        end=datetime(2026, 6, 5),
    )
    await _make_segment(db_session, user=user, trip=trip_b, raw=raw)
    await db_session.commit()

    _mock_redis(monkeypatch)
    app = create_app(settings=settings)
    transport = httpx.ASGITransport(app=app)
    async with (
        app.router.lifespan_context(app),
        httpx.AsyncClient(
            transport=transport,
            base_url="http://test",
            cookies=_cookie(user, settings),
        ) as c,
    ):
        r = await c.post(
            f"/inbox/{raw.id}/confirm?target_trip={trip_a.id}",
            follow_redirects=False,
        )

    assert r.status_code == 400


@pytest.mark.asyncio
async def test_confirm_omitted_target_trip_is_existing_behavior(
    db_url: str, monkeypatch: pytest.MonkeyPatch, db_session: AsyncSession
) -> None:
    """POST without ?target_trip: segments stay in their auto-trip; parse_status=parsed."""
    monkeypatch.setenv("DATABASE_URL", db_url)
    settings = Settings()

    user = await _make_user(db_session)
    raw = await _make_raw(db_session)
    trip_b = await _make_trip(
        db_session,
        user=user,
        title="Auto-trip B",
        start=datetime(2026, 6, 1),
        end=datetime(2026, 6, 5),
    )
    seg = await _make_segment(db_session, user=user, trip=trip_b, raw=raw)
    await db_session.commit()

    _mock_redis(monkeypatch)
    app = create_app(settings=settings)
    transport = httpx.ASGITransport(app=app)
    async with (
        app.router.lifespan_context(app),
        httpx.AsyncClient(
            transport=transport,
            base_url="http://test",
            cookies=_cookie(user, settings),
        ) as c,
    ):
        # No ?target_trip param.
        r = await c.post(f"/inbox/{raw.id}/confirm", follow_redirects=False)

    assert r.status_code == 303

    await db_session.refresh(raw)
    assert raw.parse_status == "parsed"

    # Segment still belongs to auto-trip B (no reassignment).
    await db_session.refresh(seg)
    assert seg.trip_id == trip_b.id

    # Auto-trip B still exists.
    still_b = (
        await db_session.execute(select(Trip).where(Trip.id == trip_b.id))
    ).scalar_one_or_none()
    assert still_b is not None


@pytest.mark.asyncio
async def test_confirm_with_target_trip_preserves_other_trips_with_segments(
    db_url: str, monkeypatch: pytest.MonkeyPatch, db_session: AsyncSession
) -> None:
    """Trip B is NOT deleted if it still has segments from a different raw_email.

    Setup:
    - raw_email_1 has 1 segment in trip B.
    - raw_email_2 also has 1 segment in trip B (different email).
    - Confirm raw_email_1 with target=trip_a.
    - Segment from raw_1 moves to trip_a; trip B still has raw_2's segment → not deleted.
    """
    monkeypatch.setenv("DATABASE_URL", db_url)
    settings = Settings()

    user = await _make_user(db_session)

    raw1 = await _make_raw(db_session)
    raw2 = RawEmail(
        id=uuid.uuid4(),
        received_at=datetime.now(tz=UTC),
        to_address="oliver@trips.example.com",
        from_address="y@z.com",
        subject="Second email",
        message_id=f"<{uuid.uuid4()}@z>",
        mime_blob=_MIME,
        headers={},
        parse_status="review",
    )
    db_session.add(raw2)
    await db_session.flush()

    trip_a = await _make_trip(
        db_session,
        user=user,
        title="Trip A",
        start=datetime(2026, 5, 1),
        end=datetime(2026, 5, 10),
    )
    trip_b = await _make_trip(
        db_session,
        user=user,
        title="Auto-trip B",
        start=datetime(2026, 6, 1),
        end=datetime(2026, 6, 5),
    )

    # raw1 → segment in trip B.
    seg1 = await _make_segment(
        db_session,
        user=user,
        trip=trip_b,
        raw=raw1,
        start=datetime(2026, 6, 1, 10, tzinfo=UTC),
    )
    # raw2 → segment ALSO in trip B.
    seg2 = await _make_segment(
        db_session,
        user=user,
        trip=trip_b,
        raw=raw2,
        start=datetime(2026, 6, 3, 10, tzinfo=UTC),
    )
    await db_session.commit()

    _mock_redis(monkeypatch)
    with patch("trip_tracker.routes.inbox.enqueue_meili_sync", new=AsyncMock()):
        app = create_app(settings=settings)
        transport = httpx.ASGITransport(app=app)
        async with (
            app.router.lifespan_context(app),
            httpx.AsyncClient(
                transport=transport,
                base_url="http://test",
                cookies=_cookie(user, settings),
            ) as c,
        ):
            # Only confirm raw1 with target_trip=A.
            r = await c.post(
                f"/inbox/{raw1.id}/confirm?target_trip={trip_a.id}",
                follow_redirects=False,
            )

    assert r.status_code == 303

    # seg1 moved to trip_a.
    await db_session.refresh(seg1)
    assert seg1.trip_id == trip_a.id

    # seg2 still in trip_b (from raw2).
    await db_session.refresh(seg2)
    assert seg2.trip_id == trip_b.id

    # Trip B must NOT be deleted — it still owns seg2.
    surviving_b = (
        await db_session.execute(select(Trip).where(Trip.id == trip_b.id))
    ).scalar_one_or_none()
    assert surviving_b is not None, "Trip B must survive because it still has seg2"


# ---------------------------------------------------------------------------
# Documents on the trip the segments leave
# ---------------------------------------------------------------------------


async def _make_document(
    db: AsyncSession, *, user: User, trip: Trip, segment: Segment | None, sha: str
) -> Document:
    doc = Document(
        owner_user_id=user.id,
        trip_id=trip.id,
        segment_id=segment.id if segment else None,
        filename="ticket.pdf",
        mime_type="application/pdf",
        size_bytes=1,
        sha256=sha * 64,
        storage_key=f"{sha * 2}/{sha * 64}",
    )
    db.add(doc)
    await db.flush()
    return doc


async def _two_trips(db: AsyncSession, user: User) -> tuple[Trip, Trip]:
    """(target, the trip the parser created)"""
    target = await _make_trip(
        db, user=user, title="Target", start=datetime(2026, 5, 1), end=datetime(2026, 5, 10)
    )
    auto = await _make_trip(
        db, user=user, title="Auto", start=datetime(2026, 6, 1), end=datetime(2026, 6, 5)
    )
    return target, auto


@pytest.mark.asyncio
async def test_confirm_moves_documents_linked_to_moved_segments(
    db_session: AsyncSession, authenticated_client_factory, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Otherwise deleting the emptied trip cascades them away."""
    user = await _make_user(db_session)
    raw = await _make_raw(db_session)
    target, auto = await _two_trips(db_session, user)
    seg = await _make_segment(db_session, user=user, trip=auto, raw=raw)
    doc = await _make_document(db_session, user=user, trip=auto, segment=seg, sha="a")
    await db_session.commit()

    _mock_redis(monkeypatch)
    sync = AsyncMock()
    monkeypatch.setattr("trip_tracker.routes.inbox.enqueue_meili_sync", sync)
    async with authenticated_client_factory(user) as c:
        r = await c.post(f"/inbox/{raw.id}/confirm?target_trip={target.id}")
    assert r.status_code == 303

    rows = (await db_session.execute(select(Document.trip_id, Document.segment_id))).all()
    assert [tuple(row) for row in rows] == [(target.id, seg.id)]
    trips = (await db_session.execute(select(Trip.id))).scalars().all()
    assert trips == [target.id], "the emptied trip is still cleaned up"
    # The search index stores each document's trip and travelers.
    synced = [(call.kwargs["entity"], call.kwargs["entity_id"]) for call in sync.await_args_list]
    assert ("document", doc.id) in synced


@pytest.mark.asyncio
async def test_confirm_moves_the_emails_documents_that_have_only_a_trip(
    db_session: AsyncSession, authenticated_client_factory, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Ingest attaches a PDF to the trip alone when its filename matches no
    segment. Left behind, it would keep the emptied trip alive."""
    user = await _make_user(db_session)
    raw = await _make_raw(db_session)
    target, auto = await _two_trips(db_session, user)
    await _make_segment(db_session, user=user, trip=auto, raw=raw)
    doc = await _make_document(db_session, user=user, trip=auto, segment=None, sha="c")
    doc.raw_email_id = raw.id
    await db_session.commit()

    _mock_redis(monkeypatch)
    sync = AsyncMock()
    monkeypatch.setattr("trip_tracker.routes.inbox.enqueue_meili_sync", sync)
    async with authenticated_client_factory(user) as c:
        r = await c.post(f"/inbox/{raw.id}/confirm?target_trip={target.id}")
    assert r.status_code == 303

    assert (await db_session.execute(select(Document.trip_id))).scalars().all() == [target.id]
    assert (await db_session.execute(select(Trip.id))).scalars().all() == [target.id]
    synced = [(call.kwargs["entity"], call.kwargs["entity_id"]) for call in sync.await_args_list]
    assert ("document", doc.id) in synced


@pytest.mark.asyncio
async def test_confirm_keeps_a_trip_that_still_has_documents(
    db_session: AsyncSession, authenticated_client_factory, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A document attached to the trip itself isn't part of the email, so it
    stays, and so does its trip."""
    user = await _make_user(db_session)
    raw = await _make_raw(db_session)
    target, auto = await _two_trips(db_session, user)
    seg = await _make_segment(db_session, user=user, trip=auto, raw=raw)
    await _make_document(db_session, user=user, trip=auto, segment=None, sha="b")
    await db_session.commit()

    _mock_redis(monkeypatch)
    monkeypatch.setattr("trip_tracker.routes.inbox.enqueue_meili_sync", AsyncMock())
    async with authenticated_client_factory(user) as c:
        r = await c.post(f"/inbox/{raw.id}/confirm?target_trip={target.id}")
    assert r.status_code == 303

    await db_session.refresh(seg)
    assert seg.trip_id == target.id
    docs = (await db_session.execute(select(Document.trip_id))).scalars().all()
    assert docs == [auto.id]


# ---------------------------------------------------------------------------
# Expenses on the trip the segments leave
# ---------------------------------------------------------------------------


def _expense(user: User, trip: Trip, segment: Segment | None) -> Expense:
    return Expense(
        trip_id=trip.id,
        segment_id=segment.id if segment else None,
        owner_user_id=user.id,
        amount_minor=1000,
        currency="USD",
        fx_rate=1,
        amount_home_minor=1000,
        home_currency="USD",
        category="transit",
        incurred_on=date(2026, 6, 1),
    )


@pytest.mark.asyncio
async def test_confirm_moves_expenses_linked_to_moved_segments(
    db_session: AsyncSession, authenticated_client_factory, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Two on one priced segment: both move, and confirm neither fails on the
    pair nor adds an automatic third."""
    user = await _make_user(db_session)
    raw = await _make_raw(db_session)
    target, auto = await _two_trips(db_session, user)
    seg = await _make_segment(db_session, user=user, trip=auto, raw=raw)
    seg.details = {"total_price": 10.0, "price_currency": "USD"}
    db_session.add_all([_expense(user, auto, seg), _expense(user, auto, seg)])
    await db_session.commit()

    _mock_redis(monkeypatch)
    monkeypatch.setattr("trip_tracker.routes.inbox.enqueue_meili_sync", AsyncMock())
    async with authenticated_client_factory(user) as c:
        r = await c.post(f"/inbox/{raw.id}/confirm?target_trip={target.id}")
    assert r.status_code == 303

    rows = (await db_session.execute(select(Expense.trip_id, Expense.segment_id))).all()
    assert [tuple(row) for row in rows] == [(target.id, seg.id)] * 2
    trips = (await db_session.execute(select(Trip.id))).scalars().all()
    assert trips == [target.id], "the emptied trip is still cleaned up"


@pytest.mark.asyncio
async def test_confirm_keeps_a_trip_that_still_has_expenses(
    db_session: AsyncSession, authenticated_client_factory, monkeypatch: pytest.MonkeyPatch
) -> None:
    user = await _make_user(db_session)
    raw = await _make_raw(db_session)
    target, auto = await _two_trips(db_session, user)
    await _make_segment(db_session, user=user, trip=auto, raw=raw)
    db_session.add(_expense(user, auto, None))
    await db_session.commit()

    _mock_redis(monkeypatch)
    monkeypatch.setattr("trip_tracker.routes.inbox.enqueue_meili_sync", AsyncMock())
    async with authenticated_client_factory(user) as c:
        r = await c.post(f"/inbox/{raw.id}/confirm?target_trip={target.id}")
    assert r.status_code == 303

    assert (await db_session.execute(select(Expense.trip_id))).scalars().all() == [auto.id]


# ---------------------------------------------------------------------------
# Replacing an exchanged ticket
# ---------------------------------------------------------------------------


async def _exchange(db: AsyncSession) -> tuple[User, RawEmail, Segment, Segment]:
    """(user, the exchange email, the old segment, the new one). Both emails
    are in review, the older one too."""
    user = await _make_user(db)
    trip = await _make_trip(
        db, user=user, title="Paris", start=datetime(2026, 6, 1), end=datetime(2026, 6, 5)
    )
    segments = []
    for day, seats in ((1, "21"), (2, "35")):
        raw = await _make_raw(db)
        seg = await _make_segment(db, user=user, trip=trip, raw=raw)
        seg.confirmation_number = "QX7RTW"
        seg.details = {"seats": seats}
        seg.created_at = datetime(2026, 5, day, tzinfo=UTC)
        segments.append(seg)
    await db.commit()
    return user, raw, segments[0], segments[1]


@pytest.mark.asyncio
async def test_inbox_offers_to_replace_the_old_ticket(
    db_session: AsyncSession, authenticated_client_factory
) -> None:
    user, raw, old, _ = await _exchange(db_session)
    async with authenticated_client_factory(user) as c:
        r = await c.get("/inbox")
    assert f"/inbox/{raw.id}/confirm?replace={old.id}" in r.text
    assert "21" in r.text
    assert "35" in r.text
    assert r.text.count("?replace=") == 1, "the older email doesn't offer the reverse"


@pytest.mark.asyncio
async def test_confirm_with_replace_retires_the_old_segment(
    db_session: AsyncSession, authenticated_client_factory, monkeypatch: pytest.MonkeyPatch
) -> None:
    user, raw, old, new = await _exchange(db_session)
    _mock_redis(monkeypatch)
    sync = AsyncMock()
    monkeypatch.setattr("trip_tracker.routes.inbox.enqueue_meili_sync", sync)
    async with authenticated_client_factory(user) as c:
        r = await c.post(f"/inbox/{raw.id}/confirm?replace={old.id}")
        page = await c.get("/inbox")
    assert r.status_code == 303

    for obj in (raw, old, new):
        await db_session.refresh(obj)
    assert raw.parse_status == "parsed"
    assert (old.status, old.superseded_by) == ("cancelled", new.id)
    assert (new.status, new.superseded_by) == ("confirmed", None)
    synced = [(call.kwargs["entity"], call.kwargs["entity_id"]) for call in sync.await_args_list]
    assert synced == [("segment", old.id)]
    assert "?replace=" not in page.text


@pytest.mark.asyncio
async def test_confirm_without_replace_keeps_both(
    db_session: AsyncSession, authenticated_client_factory, monkeypatch: pytest.MonkeyPatch
) -> None:
    user, raw, old, _ = await _exchange(db_session)
    _mock_redis(monkeypatch)
    async with authenticated_client_factory(user) as c:
        r = await c.post(f"/inbox/{raw.id}/confirm")
    assert r.status_code == 303
    await db_session.refresh(old)
    assert (old.status, old.superseded_by) == ("confirmed", None)


@pytest.mark.asyncio
async def test_confirm_refuses_to_replace_an_unrelated_segment(
    db_session: AsyncSession, authenticated_client_factory, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Including one that belongs to someone else, or that changed since the
    page was loaded."""
    user, raw, old, _ = await _exchange(db_session)
    old.confirmation_number = "OTHER1"
    await db_session.commit()
    _mock_redis(monkeypatch)
    async with authenticated_client_factory(user) as c:
        r = await c.post(f"/inbox/{raw.id}/confirm?replace={old.id}")
    assert r.status_code == 409
    for obj in (raw, old):
        await db_session.refresh(obj)
    assert (raw.parse_status, old.status) == ("review", "confirmed")


@pytest.mark.asyncio
async def test_inbox_shows_both_departures(
    db_session: AsyncSession, authenticated_client_factory
) -> None:
    user, raw, old, new = await _exchange(db_session)
    old.start_at = datetime(2026, 6, 1, 8, 40, tzinfo=UTC)
    new.start_at = datetime(2026, 6, 3, 13, 5, tzinfo=UTC)
    old.start_tz, new.start_tz = "Europe/Paris", "not a zone"
    await db_session.commit()
    async with authenticated_client_factory(user) as c:
        r = await c.get("/inbox")
    assert f"/inbox/{raw.id}/confirm?replace={old.id}" in r.text
    assert "2026-06-01 10:40 (Europe/Paris)" in r.text
    assert "2026-06-03 13:05 (UTC)" in r.text


@pytest.mark.asyncio
async def test_both_legs_can_be_replaced_together(
    db_session: AsyncSession, authenticated_client_factory, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Confirming closes the email, so a second one couldn't be replaced later."""
    user, raw, old, new = await _exchange(db_session)
    trip = await db_session.get(Trip, old.trip_id)
    old_raw = await db_session.get(RawEmail, old.raw_email_id)
    legs = []
    for source, like in ((old_raw, old), (raw, new)):
        leg = await _make_segment(db_session, user=user, trip=trip, raw=source)
        leg.confirmation_number = "QX7RTW"
        leg.start_at = like.start_at + timedelta(days=3)
        leg.start_location, leg.end_location = {"name": "Nice"}, {"name": "Paris"}
        leg.details = like.details
        leg.created_at = like.created_at
        legs.append(leg)
    for seg in (old, new):
        seg.start_location, seg.end_location = {"name": "Paris"}, {"name": "Nice"}
    await db_session.commit()

    _mock_redis(monkeypatch)
    async with authenticated_client_factory(user) as c:
        page = await c.get("/inbox")
        links = re.findall(r'action="(/inbox/[^"]*replace=[^"]*replace=[^"]*)"', page.text)
        assert len(links) == 1
        r = await c.post(html.unescape(links[0]))
    assert r.status_code == 303
    for before, after in ((old, new), (legs[0], legs[1])):
        await db_session.refresh(before)
        assert (before.status, before.superseded_by) == ("cancelled", after.id)


@pytest.mark.asyncio
@pytest.mark.parametrize("own_trip", [True, False])
async def test_replacement_joins_the_old_tickets_trip(
    db_session: AsyncSession,
    authenticated_client_factory,
    monkeypatch: pytest.MonkeyPatch,
    own_trip: bool,
) -> None:
    """A later departure can land on a trip of its own. If the old trip is
    someone else's, the new ticket stays where it is."""
    user, raw, old, new = await _exchange(db_session)
    other = await _make_trip(
        db_session, user=user, title="Auto", start=datetime(2026, 6, 9), end=datetime(2026, 6, 9)
    )
    new.trip_id = other.id
    new.start_at = datetime(2026, 6, 9, 8, 0, tzinfo=UTC)
    new.end_at = None
    old_trip = await db_session.get(Trip, old.trip_id)
    assert old_trip is not None
    if not own_trip:
        owner = User(oidc_subject="sam", email="sam@example.com", display_name="Sam Example")
        db_session.add(owner)
        await db_session.flush()
        old_trip.created_by = owner.id
    await db_session.commit()
    old_trip_id, other_id = old_trip.id, other.id

    _mock_redis(monkeypatch)
    monkeypatch.setattr("trip_tracker.routes.inbox.enqueue_meili_sync", AsyncMock())
    async with authenticated_client_factory(user) as c:
        r = await c.post(f"/inbox/{raw.id}/confirm?replace={old.id}")
    assert r.status_code == 303
    await db_session.refresh(old)
    await db_session.refresh(new)
    assert (old.status, old.superseded_by) == ("cancelled", new.id)
    assert new.trip_id == (old_trip_id if own_trip else other_id)
    trips = set((await db_session.execute(select(Trip.id))).scalars())
    assert trips == ({old_trip_id} if own_trip else {old_trip_id, other_id})
    if own_trip:
        await db_session.refresh(old_trip)
        assert old_trip.end_date == date(2026, 6, 9)


def test_replace_all_needs_one_old_segment_per_new_one() -> None:
    a, b, c, x, y = (Segment(id=uuid.uuid4()) for _ in range(5))
    # Two trips on one route: each new one is offered both, nearest first.
    assert _one_old_per_leg([(a, x), (b, x), (a, y), (b, y)]) == [a.id, b.id]
    assert _one_old_per_leg([(a, x), (b, y), (c, y)]) == [], "c would be left over"
    assert _one_old_per_leg([(a, x)]) == []
