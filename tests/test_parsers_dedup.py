"""Dedup gate: find existing Segment matching a SegmentDraft (strong match)."""

from __future__ import annotations

from datetime import UTC, date, datetime
from typing import Any

import pytest
from sqlalchemy.ext.asyncio import AsyncSession

from trip_tracker.models.segment import Segment
from trip_tracker.models.trip import Trip
from trip_tracker.models.user import User
from trip_tracker.parsers.base import SegmentDraft
from trip_tracker.parsers.dedup import check_draft, describe_seats, find_existing_segment


async def _make_user(db: AsyncSession, oidc: str = "u1") -> User:
    user = User(oidc_subject=oidc, email=f"{oidc}@x.com", display_name=oidc)
    db.add(user)
    await db.flush()
    return user


async def _make_trip(db: AsyncSession, user: User) -> Trip:
    trip = Trip(
        title="Test Trip",
        start_date=date(2026, 6, 1),
        end_date=date(2026, 6, 7),
        created_by=user.id,
    )
    db.add(trip)
    await db.flush()
    return trip


async def _seed_segment(
    db: AsyncSession,
    user: User,
    trip: Trip,
    *,
    type_: str = "flight",
    provider: str | None = "Air France",
    confirmation: str | None = "XM8SK3",
    start_at: datetime | None = None,
    start_iata: str | None = "JFK",
    end_iata: str | None = "CDG",
    status: str = "confirmed",
) -> Segment:
    seg = Segment(
        trip_id=trip.id,
        owner_user_id=user.id,
        type=type_,
        status=status,
        confirmation_number=confirmation,
        provider=provider,
        start_at=start_at or datetime(2026, 6, 4, 16, 55, tzinfo=UTC),
        start_tz="UTC",
        start_location={"iata": start_iata} if start_iata else None,
        end_location={"iata": end_iata} if end_iata else None,
        details={},
        parse_source="test",
        parse_confidence=0.9,
    )
    db.add(seg)
    await db.flush()
    return seg


def _draft(
    *,
    type_: str = "flight",
    provider: str | None = "Air France",
    confirmation: str | None = "XM8SK3",
    start_at: datetime | None = None,
    start_iata: str | None = "LAX",
    end_iata: str | None = "ORD",
) -> SegmentDraft:
    return SegmentDraft(
        type=type_,  # type: ignore[arg-type]
        confirmation_number=confirmation,
        provider=provider,
        start_at=start_at or datetime(2026, 7, 1, 10, 0, tzinfo=UTC),
        start_tz="UTC",
        start_location={"iata": start_iata} if start_iata else None,
        end_location={"iata": end_iata} if end_iata else None,
    )


@pytest.mark.asyncio
async def test_strong_match_same_conf_same_provider(db_session: AsyncSession) -> None:
    user = await _make_user(db_session)
    trip = await _make_trip(db_session, user)
    seeded = await _seed_segment(db_session, user, trip)

    hit = await find_existing_segment(db_session, user.id, _draft())
    assert hit is not None
    assert hit.id == seeded.id


@pytest.mark.asyncio
async def test_strong_match_case_insensitive_provider(db_session: AsyncSession) -> None:
    user = await _make_user(db_session)
    trip = await _make_trip(db_session, user)
    seeded = await _seed_segment(db_session, user, trip, provider="AIR FRANCE")

    hit = await find_existing_segment(db_session, user.id, _draft(provider="  air france  "))
    assert hit is not None
    assert hit.id == seeded.id


@pytest.mark.asyncio
async def test_strong_match_different_provider_returns_none(
    db_session: AsyncSession,
) -> None:
    user = await _make_user(db_session)
    trip = await _make_trip(db_session, user)
    await _seed_segment(db_session, user, trip, provider="Air France")

    hit = await find_existing_segment(db_session, user.id, _draft(provider="Delta"))
    assert hit is None


@pytest.mark.asyncio
async def test_strong_match_null_conf_returns_none(db_session: AsyncSession) -> None:
    """Both sides must be non-null for a strong match."""
    user = await _make_user(db_session)
    trip = await _make_trip(db_session, user)

    # Case 1: seed has confirmation, draft has None → no strong match.
    await _seed_segment(db_session, user, trip, confirmation="XM8SK3")
    hit = await find_existing_segment(db_session, user.id, _draft(confirmation=None))
    assert hit is None

    # Case 2: seed has None, draft has a unique value → no strong match against
    # the null-conf seed. (We use a unique conf# so the previous seed can't match.)
    user2 = await _make_user(db_session, oidc="u2-nullconf")
    trip2 = await _make_trip(db_session, user2)
    await _seed_segment(db_session, user2, trip2, confirmation=None)
    hit2 = await find_existing_segment(
        db_session, user2.id, _draft(confirmation="UNIQUE-NEVER-SEEDED")
    )
    assert hit2 is None


@pytest.mark.asyncio
async def test_owner_scope_excludes_other_users(db_session: AsyncSession) -> None:
    user_a = await _make_user(db_session, oidc="user-a")
    user_b = await _make_user(db_session, oidc="user-b")
    trip_b = await _make_trip(db_session, user_b)
    await _seed_segment(db_session, user_b, trip_b)

    hit = await find_existing_segment(db_session, user_a.id, _draft())
    assert hit is None


@pytest.mark.asyncio
async def test_cancelled_segments_excluded(db_session: AsyncSession) -> None:
    user = await _make_user(db_session)
    trip = await _make_trip(db_session, user)
    await _seed_segment(db_session, user, trip, status="cancelled")

    hit = await find_existing_segment(db_session, user.id, _draft())
    assert hit is None


# ---------- Medium match (Task A3) ----------


@pytest.mark.asyncio
async def test_medium_flight_within_30min_iata_match(db_session: AsyncSession) -> None:
    user = await _make_user(db_session)
    trip = await _make_trip(db_session, user)
    seeded = await _seed_segment(
        db_session,
        user,
        trip,
        provider=None,
        confirmation=None,
        start_at=datetime(2026, 6, 4, 16, 55, tzinfo=UTC),
        start_iata="JFK",
        end_iata="CDG",
    )

    hit = await find_existing_segment(
        db_session,
        user.id,
        _draft(
            provider=None,
            confirmation=None,
            start_at=datetime(2026, 6, 4, 17, 10, tzinfo=UTC),
            start_iata="JFK",
            end_iata="CDG",
        ),
    )
    assert hit is not None
    assert hit.id == seeded.id


@pytest.mark.asyncio
async def test_medium_flight_31min_apart_returns_none(db_session: AsyncSession) -> None:
    user = await _make_user(db_session)
    trip = await _make_trip(db_session, user)
    await _seed_segment(
        db_session,
        user,
        trip,
        provider=None,
        confirmation=None,
        start_at=datetime(2026, 6, 4, 16, 55, tzinfo=UTC),
        start_iata="JFK",
        end_iata="CDG",
    )

    hit = await find_existing_segment(
        db_session,
        user.id,
        _draft(
            provider=None,
            confirmation=None,
            start_at=datetime(2026, 6, 4, 17, 26, tzinfo=UTC),
            start_iata="JFK",
            end_iata="CDG",
        ),
    )
    assert hit is None


@pytest.mark.asyncio
async def test_medium_flight_different_iata_returns_none(db_session: AsyncSession) -> None:
    user = await _make_user(db_session)
    trip = await _make_trip(db_session, user)
    await _seed_segment(
        db_session,
        user,
        trip,
        provider=None,
        confirmation=None,
        start_at=datetime(2026, 6, 4, 16, 55, tzinfo=UTC),
        start_iata="JFK",
        end_iata="CDG",
    )

    hit = await find_existing_segment(
        db_session,
        user.id,
        _draft(
            provider=None,
            confirmation=None,
            start_at=datetime(2026, 6, 4, 17, 10, tzinfo=UTC),
            start_iata="JFK",
            end_iata="ORY",
        ),
    )
    assert hit is None


@pytest.mark.asyncio
async def test_medium_lodging_same_hotel_same_date(db_session: AsyncSession) -> None:
    user = await _make_user(db_session)
    trip = await _make_trip(db_session, user)
    seeded = Segment(
        trip_id=trip.id,
        owner_user_id=user.id,
        type="lodging",
        status="confirmed",
        confirmation_number=None,
        provider=None,
        start_at=datetime(2026, 6, 5, 15, 0, tzinfo=UTC),
        start_tz="UTC",
        start_location={"name": "Hotel des Grands Boulevards"},
        end_location=None,
        details={},
        parse_source="test",
        parse_confidence=0.9,
    )
    db_session.add(seeded)
    await db_session.flush()

    draft = SegmentDraft(
        type="lodging",  # type: ignore[arg-type]
        confirmation_number=None,
        provider=None,
        start_at=datetime(2026, 6, 5, 17, 30, tzinfo=UTC),
        start_tz="UTC",
        start_location={"name": "HOTEL DES GRANDS BOULEVARDS"},
        end_location=None,
    )

    hit = await find_existing_segment(db_session, user.id, draft)
    assert hit is not None
    assert hit.id == seeded.id


@pytest.mark.asyncio
async def test_medium_lodging_different_date_returns_none(db_session: AsyncSession) -> None:
    user = await _make_user(db_session)
    trip = await _make_trip(db_session, user)
    seeded = Segment(
        trip_id=trip.id,
        owner_user_id=user.id,
        type="lodging",
        status="confirmed",
        confirmation_number=None,
        provider=None,
        start_at=datetime(2026, 6, 5, 15, 0, tzinfo=UTC),
        start_tz="UTC",
        start_location={"name": "Hotel des Grands Boulevards"},
        end_location=None,
        details={},
        parse_source="test",
        parse_confidence=0.9,
    )
    db_session.add(seeded)
    await db_session.flush()

    draft = SegmentDraft(
        type="lodging",  # type: ignore[arg-type]
        confirmation_number=None,
        provider=None,
        start_at=datetime(2026, 6, 6, 15, 0, tzinfo=UTC),
        start_tz="UTC",
        start_location={"name": "Hotel des Grands Boulevards"},
        end_location=None,
    )

    hit = await find_existing_segment(db_session, user.id, draft)
    assert hit is None


@pytest.mark.asyncio
async def test_cross_type_strong_match_still_hits(db_session: AsyncSession) -> None:
    """Spec §3.1 rule 1 does not include `type` in the strong match key.

    Documenting current spec-as-written behavior: a flight draft with the same
    provider+confirmation as a seeded lodging segment IS treated as a match.
    Flagged for spec follow-up if the team decides this should change.
    """
    user = await _make_user(db_session)
    trip = await _make_trip(db_session, user)
    seeded = Segment(
        trip_id=trip.id,
        owner_user_id=user.id,
        type="lodging",
        status="confirmed",
        confirmation_number="ABC123",
        provider="Marriott",
        start_at=datetime(2026, 6, 5, 15, 0, tzinfo=UTC),
        start_tz="UTC",
        start_location={"name": "Marriott Paris"},
        end_location=None,
        details={},
        parse_source="test",
        parse_confidence=0.9,
    )
    db_session.add(seeded)
    await db_session.flush()

    draft = _draft(
        type_="flight",
        provider="Marriott",
        confirmation="ABC123",
    )

    hit = await find_existing_segment(db_session, user.id, draft)
    assert hit is not None
    assert hit.id == seeded.id


# ---------------------------------------------------------------------------
# Same booking and departure: a duplicate, or a ticket that was exchanged?
# ---------------------------------------------------------------------------

_DEPARTS = datetime(2026, 9, 14, 8, 40, tzinfo=UTC)
# The two shapes Haiku gave for the same booking, before and after an exchange.
_OLD_SEATS = {"seats": [{"seat": 21, "carriage": 4}, {"seat": 22, "carriage": 4}]}
_NEW_SEATS = {"seats": "Carriage 4, Seat 35 & 38 (Club Duo, Upstairs)"}


async def _seed_train(db: AsyncSession, details: dict[str, Any], **kw: Any) -> tuple[User, Segment]:
    user = await _make_user(db)
    trip = await _make_trip(db, user)
    kw = {"provider": "SNCF Voyageurs", "confirmation": "QX7RTW", "start_at": _DEPARTS} | kw
    seg = await _seed_segment(db, user, trip, type_="train", start_iata=None, end_iata=None, **kw)
    seg.start_tz = "Europe/Paris"
    seg.details = details
    await db.flush()
    return user, seg


def _train_draft(details: dict[str, Any], **kw: Any) -> SegmentDraft:
    fields: dict[str, Any] = {
        "type": "train",
        "confirmation_number": "QX7RTW",
        "provider": "SNCF Voyageurs TGV INOUI",
        "start_at": _DEPARTS,
        "start_tz": "Europe/Paris",
        "details": details,
    }
    return SegmentDraft(**(fields | kw))


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("old", "new", "provider", "expected"),
    [
        (_OLD_SEATS, _NEW_SEATS, "SNCF Voyageurs TGV INOUI", "replacement"),
        # The same provider used to make this a duplicate, dropping the new seats.
        (_OLD_SEATS, _NEW_SEATS, "SNCF Voyageurs", "replacement"),
        ({"seat_number": "12A"}, {"seat": "12B"}, "SNCF Voyageurs", "replacement"),
        # Without seats to compare, only another provider name leaves a doubt.
        ({}, _NEW_SEATS, "SNCF Voyageurs TGV INOUI", "replacement"),
        ({}, _NEW_SEATS, "SNCF Voyageurs", "duplicate"),
        # The same seats, worded differently or with less detail.
        (_OLD_SEATS, {"seats": "Seats 21, 22"}, "SNCF Voyageurs TGV INOUI", "duplicate"),
        (_OLD_SEATS, _OLD_SEATS, "SNCF Voyageurs", "duplicate"),
    ],
)
async def test_same_booking_and_departure(
    db_session: AsyncSession,
    old: dict[str, Any],
    new: dict[str, Any],
    provider: str,
    expected: str,
) -> None:
    user, seg = await _seed_train(db_session, old)
    verdict = await check_draft(db_session, user.id, _train_draft(new, provider=provider))
    assert verdict.kind == expected
    assert verdict.existing is not None
    assert verdict.existing.id == seg.id


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "change",
    [
        {"confirmation_number": "OTHER1"},
        {"confirmation_number": None},
        {"type": "transfer"},
        # The return leg of the same booking.
        {"start_at": datetime(2026, 9, 14, 17, 0, tzinfo=UTC)},
        # Same local time in another timezone: a connection after a long flight.
        {"start_at": datetime(2026, 9, 14, 17, 40, tzinfo=UTC), "start_tz": "America/Los_Angeles"},
    ],
)
async def test_other_bookings_and_departures_are_fresh(
    db_session: AsyncSession, change: dict[str, Any]
) -> None:
    user, _ = await _seed_train(db_session, _OLD_SEATS)
    verdict = await check_draft(db_session, user.id, _train_draft(_NEW_SEATS, **change))
    assert (verdict.kind, verdict.existing) == ("fresh", None)


@pytest.mark.asyncio
async def test_local_time_stored_as_utc_is_the_same_departure(db_session: AsyncSession) -> None:
    """Some vendor packs do that: 10:40 in Paris becomes 10:40 UTC."""
    user, _ = await _seed_train(db_session, _OLD_SEATS)
    draft = _train_draft(
        _NEW_SEATS, start_at=datetime(2026, 9, 14, 10, 40, tzinfo=UTC), start_tz="UTC"
    )
    assert (await check_draft(db_session, user.id, draft)).kind == "replacement"


@pytest.mark.asyncio
async def test_unknown_timezone_and_naive_time_do_not_raise(db_session: AsyncSession) -> None:
    """Both come from the LLM."""
    user, _ = await _seed_train(db_session, _OLD_SEATS)
    draft = _train_draft(_NEW_SEATS, start_at=_DEPARTS.replace(tzinfo=None), start_tz="Paris time")
    assert (await check_draft(db_session, user.id, draft)).kind == "replacement"


@pytest.mark.asyncio
async def test_unknown_timezone_counts_as_utc(db_session: AsyncSession) -> None:
    user, seg = await _seed_train(db_session, _OLD_SEATS)
    seg.start_tz = "Paris time"
    await db_session.flush()
    draft = _train_draft(
        _NEW_SEATS, start_at=datetime(2026, 9, 14, 10, 40, tzinfo=UTC), start_tz="UTC"
    )
    assert (await check_draft(db_session, user.id, draft)).kind == "fresh"


@pytest.mark.asyncio
async def test_replaced_segment_is_not_matched_again(db_session: AsyncSession) -> None:
    user, _ = await _seed_train(db_session, _OLD_SEATS, status="cancelled")
    assert (await check_draft(db_session, user.id, _train_draft(_NEW_SEATS))).kind == "fresh"


def test_describe_seats() -> None:
    assert describe_seats(_OLD_SEATS) == "seat 21, carriage 4; seat 22, carriage 4"
    assert describe_seats(_NEW_SEATS) == "Carriage 4, Seat 35 & 38 (Club Duo, Upstairs)"
    assert describe_seats({"seat_row": 12, "seat_number": "A", "seat_section": None}) == "12, A"
    assert describe_seats({"train_number": "8536"}) == ""
    assert describe_seats(None) == ""
