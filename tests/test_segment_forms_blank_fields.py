"""Blank optional inputs: browsers post "" for an untouched field, never omit it.

Before the fix, `end_local=""` failed datetime parsing, so a segment without
an end time could be neither created nor edited from the UI (every parsed
segment lacking end_at was uneditable), and `origin_iata=""` failed its
min_length. Required fields must still reject blanks.
"""

from __future__ import annotations

from datetime import UTC, date, datetime

import pytest
from pydantic import ValidationError
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from trip_tracker.models.segment import Segment
from trip_tracker.models.trip import Trip
from trip_tracker.models.trip_traveler import TripTraveler
from trip_tracker.models.user import User
from trip_tracker.schemas.segment_forms import CarSegmentForm, FlightSegmentForm

_TRIP = {"trip_selector": {"new_trip_title": "T"}}

# What the shared fields post when left untouched (end_tz's <select> defaults to UTC).
_BLANK_COMMON = {
    "end_local": "",
    "end_tz": "UTC",
    "provider": "",
    "confirmation_number": "",
    "notes": "",
}


# --- schema -----------------------------------------------------------------


def test_blank_optional_fields_become_none() -> None:
    form = CarSegmentForm.model_validate(
        {
            **_TRIP,
            "start_local": "2026-07-10T09:30",
            "start_tz": "UTC",
            "pickup_location": "Hertz SFO",
            "dropoff_location": "Hertz LAX",
            "pickup_city": "  ",
            "dropoff_city": "",
            "car_class": "",
            **_BLANK_COMMON,
            "end_tz": "",
        }
    )
    assert form.end_local is None
    assert form.end_tz is None
    assert form.provider is None
    assert form.confirmation_number is None
    assert form.notes is None
    assert (form.pickup_city, form.dropoff_city, form.car_class) == (None, None, None)


def test_blank_optional_field_with_min_length_becomes_none() -> None:
    form = FlightSegmentForm.model_validate(
        {
            **_TRIP,
            "start_local": "2026-07-10T09:30",
            "start_tz": "UTC",
            "origin_iata": "",
            "destination_iata": "",
        }
    )
    assert (form.origin_iata, form.destination_iata) == (None, None)


@pytest.mark.parametrize("field", ["pickup_location", "start_tz", "start_local"])
def test_blank_required_field_still_rejected(field: str) -> None:
    data = {
        **_TRIP,
        "start_local": "2026-07-10T09:30",
        "start_tz": "UTC",
        "pickup_location": "Hertz SFO",
        "dropoff_location": "Hertz LAX",
        field: "",
    }
    with pytest.raises(ValidationError) as exc:
        CarSegmentForm.model_validate(data)
    assert {e["loc"][0] for e in exc.value.errors()} == {field}


def test_filled_optional_values_untouched() -> None:
    form = CarSegmentForm.model_validate(
        {
            **_TRIP,
            "start_local": "2026-07-10T09:30",
            "start_tz": "UTC",
            "end_local": "2026-07-12T18:00",
            "end_tz": "America/Los_Angeles",
            "pickup_location": "Hertz SFO",
            "dropoff_location": "Hertz LAX",
            "provider": "Hertz",
        }
    )
    assert form.end_local == datetime(2026, 7, 12, 18, 0)
    assert form.end_tz == "America/Los_Angeles"
    assert form.provider == "Hertz"


# --- routes -----------------------------------------------------------------


async def _owner_and_trip(db: AsyncSession) -> tuple[User, Trip]:
    user = User(oidc_subject="blank", email="blank@x.com", display_name="blank")
    db.add(user)
    await db.flush()
    trip = Trip(
        title="T", start_date=date(2026, 7, 1), end_date=date(2026, 7, 20), created_by=user.id
    )
    db.add(trip)
    await db.flush()
    db.add(TripTraveler(trip_id=trip.id, user_id=user.id, role="owner"))
    await db.commit()
    return user, trip


def _car_post(trip: Trip) -> dict[str, str]:
    return {
        "type": "car",
        "status": "confirmed",
        "trip_selector_existing_trip_id": str(trip.id),
        "trip_selector_new_trip_title": "",
        "start_local": "2026-07-10T09:30",
        "start_tz": "UTC",
        "pickup_location": "Hertz SFO",
        "pickup_city": "",
        "dropoff_location": "Hertz LAX",
        "dropoff_city": "",
        "car_class": "",
        **_BLANK_COMMON,
    }


@pytest.mark.asyncio
async def test_create_without_end_time_from_browser_form(
    db_session: AsyncSession, authenticated_client_factory
) -> None:
    user, trip = await _owner_and_trip(db_session)

    async with authenticated_client_factory(user) as client:
        r = await client.post("/segments", data=_car_post(trip), follow_redirects=False)

    assert r.status_code == 303, r.text[:500]
    seg = (await db_session.execute(select(Segment))).scalar_one()
    assert seg.end_at is None
    assert seg.end_tz is None  # no orphan tz without an end time
    assert seg.provider is None
    assert seg.confirmation_number is None


@pytest.mark.asyncio
async def test_edit_segment_without_end_time_from_browser_form(
    db_session: AsyncSession, authenticated_client_factory
) -> None:
    """The reported repro: a parsed segment with no end_at, saved unchanged."""
    user, trip = await _owner_and_trip(db_session)
    seg = Segment(
        trip_id=trip.id,
        owner_user_id=user.id,
        type="car",
        status="confirmed",
        start_at=datetime(2026, 7, 10, 9, 30, tzinfo=UTC),
        start_tz="UTC",
        start_location={"name": "Hertz SFO"},
        end_location={"name": "Hertz LAX"},
        parse_source="llm:haiku-4-5",
        parse_confidence=0.85,
    )
    db_session.add(seg)
    await db_session.commit()

    async with authenticated_client_factory(user) as client:
        r = await client.post(
            f"/trips/{trip.id}/segments/{seg.id}", data=_car_post(trip), follow_redirects=False
        )

    assert r.status_code == 303, r.text[:500]
    await db_session.refresh(seg)
    assert seg.end_at is None
    assert seg.end_tz is None


@pytest.mark.asyncio
async def test_create_flight_with_blank_iata_from_browser_form(
    db_session: AsyncSession, authenticated_client_factory
) -> None:
    user, trip = await _owner_and_trip(db_session)
    data = {
        "type": "flight",
        "status": "confirmed",
        "trip_selector_existing_trip_id": str(trip.id),
        "trip_selector_new_trip_title": "",
        "start_local": "2026-07-10T09:30",
        "start_tz": "UTC",
        "flight_number": "AF1234",
        "origin_iata": "",
        "destination_iata": "",
        **_BLANK_COMMON,
    }

    async with authenticated_client_factory(user) as client:
        r = await client.post("/segments", data=data, follow_redirects=False)

    assert r.status_code == 303, r.text[:500]


@pytest.mark.parametrize("data", ["not a mapping", ["a", "b"], 42])
def test_non_mapping_input_left_to_pydantic(data: object) -> None:
    """The blank-to-None hook only rewrites dicts; anything else passes through
    so pydantic reports its own model_type error instead of the hook crashing."""
    with pytest.raises(ValidationError) as exc:
        CarSegmentForm.model_validate(data)
    assert exc.value.errors()[0]["type"] == "model_type"
