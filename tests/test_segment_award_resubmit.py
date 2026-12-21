"""A re-rendered segment form keeps the award values the user typed.

The award partial read only `existing_award` (the stored award), so any form
error (award or otherwise) blanked the award inputs on create and reverted
them to the stored award on edit; the user had to re-type them.
"""

from __future__ import annotations

import html
import re
from datetime import UTC, date, datetime

import pytest
from sqlalchemy.ext.asyncio import AsyncSession

from trip_tracker.models.segment import Segment
from trip_tracker.models.trip import Trip
from trip_tracker.models.trip_traveler import TripTraveler
from trip_tracker.models.user import User

_TYPED = {
    "award_program": "Delta SkyMiles",
    "award_points_spent": "45000",
    "award_cash_copay_minor": "560",
    "award_cash_copay_currency": "EUR",
    "award_cash_equivalent_minor": "",
    "award_cash_equivalent_currency": "EUR",
}
_STORED = {
    "program": "Marriott Bonvoy",
    "points_spent": 30000,
    "cash_copay_minor": 0,
    "cash_copay_currency": "USD",
}


def _input_value(page: str, name: str) -> str:
    tag = re.search(rf'<input[^>]*name="{name}"[^>]*>', page, re.S)
    assert tag is not None, f"no input {name}"
    value = re.search(r'value="([^"]*)"', tag.group(0))
    return html.unescape(value.group(1)) if value else ""


def _award_open(page: str) -> bool:
    tag = re.search(r"<details[^>]*>", page)
    assert tag is not None
    return "open" in tag.group(0)


async def _owner_and_trip(db: AsyncSession) -> tuple[User, Trip]:
    user = User(oidc_subject="rs", email="rs@x.com", display_name="rs")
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


def _flight_post(trip: Trip, **overrides: str) -> dict[str, str]:
    return {
        "type": "flight",
        "status": "confirmed",
        "trip_selector_existing_trip_id": str(trip.id),
        "start_local": "2026-06-01T09:00",
        "start_tz": "UTC",
        "flight_number": "DL44",
        **_TYPED,
        **overrides,
    }


async def _lodging_with_award(db: AsyncSession, user: User, trip: Trip) -> Segment:
    seg = Segment(
        trip_id=trip.id,
        owner_user_id=user.id,
        type="lodging",
        status="confirmed",
        start_at=datetime(2026, 6, 1, 15, tzinfo=UTC),
        start_tz="UTC",
        start_location={"name": "Hotel Lutetia"},
        details={"hotel_name": "Hotel Lutetia", "award": _STORED},
        parse_source="manual",
        parse_confidence=1.0,
    )
    db.add(seg)
    await db.commit()
    return seg


def _lodging_post(trip: Trip, **overrides: str) -> dict[str, str]:
    return {
        "type": "lodging",
        "status": "confirmed",
        "trip_selector_existing_trip_id": str(trip.id),
        "start_local": "2026-06-01T15:00",
        "start_tz": "UTC",
        "hotel_name": "Hotel Lutetia",
        **_TYPED,
        **overrides,
    }


@pytest.mark.parametrize(
    "overrides",
    [
        {"award_points_spent": "0"},  # award error
        {"start_tz": "Not/AZone"},  # non-award validation error
    ],
    ids=["award-error", "other-error"],
)
@pytest.mark.asyncio
async def test_create_rerender_keeps_typed_award_values(
    db_session: AsyncSession, authenticated_client_factory, overrides: dict[str, str]
) -> None:
    user, trip = await _owner_and_trip(db_session)

    async with authenticated_client_factory(user) as client:
        r = await client.post(
            "/segments", data=_flight_post(trip, **overrides), follow_redirects=False
        )

    assert r.status_code == 200
    expected = {**_TYPED, **{k: v for k, v in overrides.items() if k.startswith("award_")}}
    for name, value in expected.items():
        assert _input_value(r.text, name) == value, name
    assert _award_open(r.text)


@pytest.mark.asyncio
async def test_edit_rerender_shows_typed_not_stored_award(
    db_session: AsyncSession, authenticated_client_factory
) -> None:
    user, trip = await _owner_and_trip(db_session)
    seg = await _lodging_with_award(db_session, user, trip)

    async with authenticated_client_factory(user) as client:
        r = await client.post(
            f"/trips/{trip.id}/segments/{seg.id}",
            data=_lodging_post(trip, award_points_spent="-1"),
            follow_redirects=False,
        )

    assert r.status_code == 200
    assert _input_value(r.text, "award_program") == "Delta SkyMiles"
    assert _input_value(r.text, "award_points_spent") == "-1"
    # The stored award still exists (nothing was committed): keep offering to clear it.
    assert 'name="clear_award"' in r.text


@pytest.mark.asyncio
async def test_edit_rerender_keeps_clear_award_checked(
    db_session: AsyncSession, authenticated_client_factory
) -> None:
    user, trip = await _owner_and_trip(db_session)
    seg = await _lodging_with_award(db_session, user, trip)

    async with authenticated_client_factory(user) as client:
        r = await client.post(
            f"/trips/{trip.id}/segments/{seg.id}",
            data=_lodging_post(trip, clear_award="1", hotel_name=""),
            follow_redirects=False,
        )

    assert r.status_code == 200
    checkbox = re.search(r'<input[^>]*name="clear_award"[^>]*>', r.text)
    assert checkbox is not None
    assert "checked" in checkbox.group(0)


# --- guards: pages that are not a re-submission are unchanged ---------------


@pytest.mark.asyncio
async def test_edit_page_prefills_stored_award(
    db_session: AsyncSession, authenticated_client_factory
) -> None:
    user, trip = await _owner_and_trip(db_session)
    seg = await _lodging_with_award(db_session, user, trip)

    async with authenticated_client_factory(user) as client:
        r = await client.get(f"/trips/{trip.id}/segments/{seg.id}/edit")

    assert r.status_code == 200
    assert _input_value(r.text, "award_program") == "Marriott Bonvoy"
    assert _input_value(r.text, "award_points_spent") == "30000"
    assert _award_open(r.text)
    checkbox = re.search(r'<input[^>]*name="clear_award"[^>]*>', r.text)
    assert checkbox is not None
    assert "checked" not in checkbox.group(0)


@pytest.mark.asyncio
async def test_new_page_award_blank_and_collapsed(
    db_session: AsyncSession, authenticated_client_factory
) -> None:
    user, _trip = await _owner_and_trip(db_session)

    async with authenticated_client_factory(user) as client:
        r = await client.get("/segments/new?type=flight")

    assert r.status_code == 200
    assert _input_value(r.text, "award_program") == ""
    assert _input_value(r.text, "award_points_spent") == ""
    assert not _award_open(r.text)


@pytest.mark.asyncio
async def test_typed_award_value_is_escaped_once(
    db_session: AsyncSession, authenticated_client_factory
) -> None:
    """Echoing typed input into an attribute: escaped (no breakout), not double-escaped."""
    user, trip = await _owner_and_trip(db_session)
    hostile = '"><script>alert(1)</script> & Co'

    async with authenticated_client_factory(user) as client:
        r = await client.post(
            "/segments",
            data=_flight_post(trip, award_program=hostile, award_points_spent="0"),
            follow_redirects=False,
        )

    assert "<script>alert(1)</script>" not in r.text
    assert "&amp;amp;" not in r.text
    assert _input_value(r.text, "award_program") == hostile
