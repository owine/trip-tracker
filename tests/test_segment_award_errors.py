"""Award validation errors must reach the user.

_apply_award_from_form returns {"award": msg}, but the segment templates
rendered only errors._form: the page showed an empty red paragraph and the
user never learned why the save didn't happen.
"""

from __future__ import annotations

import re
from datetime import UTC, date, datetime

import pytest
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from trip_tracker.models.segment import Segment
from trip_tracker.models.trip import Trip
from trip_tracker.models.trip_traveler import TripTraveler
from trip_tracker.models.user import User

_ERROR_P = re.compile(r'<p class="mt-2 text-red-600">(.*?)</p>', re.S)


def _error_text(html: str) -> str:
    found = _ERROR_P.findall(html)
    assert found, "no error paragraph rendered"
    return " ".join(m.strip() for m in found)


async def _owner_and_trip(db: AsyncSession) -> tuple[User, Trip]:
    user = User(oidc_subject="aw", email="aw@x.com", display_name="aw")
    db.add(user)
    await db.flush()
    trip = Trip(
        title="T", start_date=date(2026, 6, 1), end_date=date(2026, 6, 5), created_by=user.id
    )
    db.add(trip)
    await db.flush()
    db.add(TripTraveler(trip_id=trip.id, user_id=user.id, role="owner"))
    await db.commit()
    return user, trip


def _flight_post(trip: Trip, **award: str) -> dict[str, str]:
    return {
        "type": "flight",
        "status": "confirmed",
        "trip_selector_existing_trip_id": str(trip.id),
        "start_local": "2026-06-01T09:00",
        "start_tz": "UTC",
        "flight_number": "DL44",
        "award_program": "Delta SkyMiles",
        **award,
    }


async def _segment_count(db: AsyncSession) -> int:
    return (await db.execute(select(func.count()).select_from(Segment))).scalar_one()


@pytest.mark.parametrize(
    ("award", "expected"),
    [
        ({"award_points_spent": "lots"}, "whole number"),
        ({"award_points_spent": "0"}, "points_spent"),
        ({"award_points_spent": "1000", "award_cash_copay_minor": "5.60"}, "whole number"),
        (
            {"award_points_spent": "1000", "award_cash_equivalent_minor": "50000"},
            "cash_equivalent_currency required",
        ),
    ],
)
@pytest.mark.asyncio
async def test_create_award_error_is_shown_and_nothing_saved(
    db_session: AsyncSession, authenticated_client_factory, award: dict, expected: str
) -> None:
    user, trip = await _owner_and_trip(db_session)

    async with authenticated_client_factory(user) as client:
        r = await client.post("/segments", data=_flight_post(trip, **award), follow_redirects=False)

    assert r.status_code == 200
    message = _error_text(r.text)
    assert expected in message
    assert "invalid literal" not in message  # no raw int() exception text
    assert await _segment_count(db_session) == 0


@pytest.mark.asyncio
async def test_edit_award_error_is_shown_and_segment_unchanged(
    db_session: AsyncSession, authenticated_client_factory
) -> None:
    user, trip = await _owner_and_trip(db_session)
    seg = Segment(
        trip_id=trip.id,
        owner_user_id=user.id,
        type="lodging",
        status="confirmed",
        start_at=datetime(2026, 6, 1, 15, tzinfo=UTC),
        start_tz="UTC",
        start_location={"name": "Hotel Lutetia"},
        details={"hotel_name": "Hotel Lutetia"},
        parse_source="manual",
        parse_confidence=1.0,
    )
    db_session.add(seg)
    await db_session.commit()

    async with authenticated_client_factory(user) as client:
        r = await client.post(
            f"/trips/{trip.id}/segments/{seg.id}",
            data={
                "type": "lodging",
                "status": "confirmed",
                "trip_selector_existing_trip_id": str(trip.id),
                "start_local": "2026-06-02T15:00",
                "start_tz": "UTC",
                "hotel_name": "Hotel Lutetia",
                "award_program": "Marriott Bonvoy",
                "award_points_spent": "-5",
            },
            follow_redirects=False,
        )

    assert r.status_code == 200
    assert "points_spent" in _error_text(r.text)
    db_session.expire_all()
    fresh = (await db_session.execute(select(Segment))).scalar_one()
    assert fresh.start_at == datetime(2026, 6, 1, 15, tzinfo=UTC)  # edit not applied
    assert "award" not in (fresh.details or {})


@pytest.mark.asyncio
async def test_award_error_reopens_award_section(
    db_session: AsyncSession, authenticated_client_factory
) -> None:
    """The error belongs to fields inside a collapsed <details>; open it."""
    user, trip = await _owner_and_trip(db_session)

    async with authenticated_client_factory(user) as client:
        r = await client.post(
            "/segments", data=_flight_post(trip, award_points_spent="0"), follow_redirects=False
        )

    details_tag = re.search(r"<details[^>]*>", r.text)
    assert details_tag is not None
    assert "open" in details_tag.group(0)
