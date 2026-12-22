"""Dedup gate: find existing Segment matching a SegmentDraft (strong match)."""

from __future__ import annotations

from datetime import UTC, date, datetime, timedelta
from typing import Any

import pytest
from sqlalchemy.ext.asyncio import AsyncSession

from trip_tracker.models.raw_email import RawEmail
from trip_tracker.models.segment import Segment
from trip_tracker.models.trip import Trip
from trip_tracker.models.user import User
from trip_tracker.parsers.base import SegmentDraft
from trip_tracker.parsers.dedup import (
    check_draft,
    describe_local_start,
    describe_seats,
    find_existing_segment,
    find_replaceable,
)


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
    confirmation: str | None = "T3STW4",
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
    confirmation: str | None = "T3STW4",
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
    await _seed_segment(db_session, user, trip, confirmation="T3STW4")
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
    ],
)
async def test_other_bookings_are_fresh(db_session: AsyncSession, change: dict[str, Any]) -> None:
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
async def test_same_local_time_elsewhere_is_another_departure(db_session: AsyncSession) -> None:
    """Such as a connection after a long flight. The seats would make it a duplicate."""
    user, _ = await _seed_train(db_session, _OLD_SEATS)
    draft = _train_draft(
        _OLD_SEATS,
        start_at=datetime(2026, 9, 14, 17, 40, tzinfo=UTC),
        start_tz="America/Los_Angeles",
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
    # A match by local time would find the same seats, so a duplicate.
    draft = _train_draft(
        _OLD_SEATS, start_at=datetime(2026, 9, 14, 10, 40, tzinfo=UTC), start_tz="UTC"
    )
    assert (await check_draft(db_session, user.id, draft)).kind == "replacement"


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


# ---------------------------------------------------------------------------
# Same booking, another departure: exchanged, or another leg?
# ---------------------------------------------------------------------------

_LATER = _DEPARTS + timedelta(hours=5)
_PARIS = {"name": "Paris Gare de Lyon"}
_NICE = {"name": "Nice Ville"}


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("old_route", "new_route", "expected"),
    [
        ((_PARIS, _NICE), (_PARIS, _NICE), "replacement"),
        ((_PARIS, _NICE), ({"city": "PARIS"}, {"city": "Nice"}), "replacement"),
        (({"name": "Zürich HB"}, _NICE), ({"name": "Zurich"}, _NICE), "replacement"),
        (({"iata": "JFK"}, {"iata": "CDG"}), ({"iata": "jfk"}, {"iata": "CDG"}), "replacement"),
        # Another airport for the same city.
        (({"iata": "JFK"}, {"iata": "CDG"}), ({"iata": "EWR"}, {"iata": "ORY"}), "replacement"),
        # Unknown, so ask.
        ((None, None), (_PARIS, _NICE), "replacement"),
        ((_PARIS, None), (_PARIS, _NICE), "replacement"),
        # The return, or the next leg.
        ((_PARIS, _NICE), (_NICE, _PARIS), "fresh"),
        ((_PARIS, _NICE), (_NICE, {"name": "Monaco"}), "fresh"),
        (({"iata": "JFK"}, {"iata": "CDG"}), ({"iata": "CDG"}, {"iata": "JFK"}), "fresh"),
        # One known difference is enough.
        ((None, _NICE), (_NICE, _PARIS), "fresh"),
        # A shared start of a word isn't the same place.
        (({"name": "Nic"}, _PARIS), (_NICE, _PARIS), "fresh"),
    ],
)
async def test_same_booking_another_departure(
    db_session: AsyncSession, old_route: Any, new_route: Any, expected: str
) -> None:
    """The provider is the same, which used to drop all of these as duplicates."""
    user, seg = await _seed_train(db_session, _OLD_SEATS)
    seg.start_location, seg.end_location = old_route
    await db_session.flush()
    draft = _train_draft(
        _OLD_SEATS,
        provider="SNCF Voyageurs",
        start_at=_LATER,
        start_location=new_route[0],
        end_location=new_route[1],
    )
    verdict = await check_draft(db_session, user.id, draft)
    assert verdict.kind == expected
    assert (verdict.existing and verdict.existing.id) == (
        seg.id if expected == "replacement" else None
    )


@pytest.mark.asyncio
async def test_unchanged_leg_is_a_duplicate_even_if_another_departure_matches(
    db_session: AsyncSession,
) -> None:
    """Two trips on the same route in one booking, sent again."""
    user, first = await _seed_train(db_session, {})
    trip = await db_session.get(Trip, first.trip_id)
    assert trip is not None
    second = await _seed_segment(
        db_session,
        user,
        trip,
        type_="train",
        provider="SNCF Voyageurs",
        confirmation="QX7RTW",
        start_at=_LATER,
        start_iata=None,
        end_iata=None,
    )
    draft = _train_draft({}, provider="SNCF Voyageurs", start_at=_LATER)
    # find_existing_segment may pick either leg; the verdict is what matters.
    assert (await check_draft(db_session, user.id, draft)).kind == "duplicate"
    assert second.id != first.id


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("start_at", "name", "expected"),
    [
        # The same check-in day at another time isn't a change.
        (datetime(2026, 6, 5, 22, 30, tzinfo=UTC), "Hotel Example", "duplicate"),
        (datetime(2026, 6, 7, 15, 0, tzinfo=UTC), "Hotel Example", "replacement"),
        (datetime(2026, 6, 7, 15, 0, tzinfo=UTC), "Another Hotel", "fresh"),
    ],
)
async def test_lodging_with_the_same_booking_code(
    db_session: AsyncSession, start_at: datetime, name: str, expected: str
) -> None:
    user = await _make_user(db_session)
    trip = await _make_trip(db_session, user)
    seg = await _seed_segment(
        db_session,
        user,
        trip,
        type_="lodging",
        provider="Example Hotels",
        start_at=datetime(2026, 6, 5, 13, 0, tzinfo=UTC),
        start_iata=None,
        end_iata=None,
    )
    seg.start_location = {"name": "Hotel Example"}
    await db_session.flush()
    draft = _draft(type_="lodging", provider="Example Hotels", start_at=start_at)
    draft.start_location, draft.end_location = {"name": name}, None
    assert (await check_draft(db_session, user.id, draft)).kind == expected


async def _replace_with_later(db: AsyncSession, details: dict[str, Any]) -> tuple[User, Segment]:
    user, old = await _seed_train(db, details)
    trip = await db.get(Trip, old.trip_id)
    assert trip is not None
    new = await _seed_segment(
        db,
        user,
        trip,
        type_="train",
        provider="SNCF Voyageurs",
        confirmation="QX7RTW",
        start_at=_LATER,
        start_iata=None,
        end_iata=None,
    )
    old.status, old.superseded_by = "cancelled", new.id
    await db.flush()
    return user, old


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("old", "sent", "expected"),
    [
        (_OLD_SEATS, _OLD_SEATS, "duplicate"),
        ({}, {}, "duplicate"),
        # Exchanged back to the first departure, in other seats.
        (_OLD_SEATS, _NEW_SEATS, "replacement"),
    ],
)
async def test_sending_a_replaced_ticket_again(
    db_session: AsyncSession, old: dict[str, Any], sent: dict[str, Any], expected: str
) -> None:
    """It mustn't come back and offer to replace its replacement."""
    user, seg = await _replace_with_later(db_session, old)
    verdict = await check_draft(db_session, user.id, _train_draft(sent))
    assert verdict.kind == expected
    if expected == "duplicate":
        assert verdict.existing is not None
        assert verdict.existing.id == seg.id


@pytest.mark.asyncio
async def test_find_replaceable_lists_the_nearest_departure_first(
    db_session: AsyncSession,
) -> None:
    user, near = await _seed_train(db_session, {})
    trip = await db_session.get(Trip, near.trip_id)
    assert trip is not None
    kw: dict[str, Any] = {
        "type_": "train",
        "confirmation": "QX7RTW",
        "start_iata": None,
        "end_iata": None,
    }
    far = await _seed_segment(db_session, user, trip, start_at=_DEPARTS - timedelta(days=7), **kw)
    new = await _seed_segment(db_session, user, trip, start_at=_LATER, **kw)
    for day, seg in enumerate((far, near, new), start=1):
        seg.created_at = datetime(2026, 5, day, tzinfo=UTC)
        raw = RawEmail(
            message_id=f"<{day}@example.com>",
            from_address="alex@example.com",
            to_address="alex@example.com",
            mime_blob=b"",
            headers={},
            parse_status="parsed",
        )
        db_session.add(raw)
        await db_session.flush()
        seg.raw_email_id = raw.id
    await db_session.flush()
    assert [s.id for s in await find_replaceable(db_session, new)] == [near.id, far.id]
    assert await find_replaceable(db_session, far) == [], "never a newer one"


def test_describe_local_start() -> None:
    draft = _train_draft({})
    assert describe_local_start(draft) == "2026-09-14 10:40 (Europe/Paris)"
    draft.start_tz = "Paris time"
    assert describe_local_start(draft) == "2026-09-14 08:40 (UTC)"
