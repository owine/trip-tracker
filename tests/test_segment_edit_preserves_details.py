"""Editing a segment must only change the details the form owns.

update_segment replaced seg.details wholesale with the form-shaped dict, so
saving an edit dropped everything the form has no input for: the stored
award when the award inputs were blank (contradicting _apply_award_from_form's
"blank → don't touch existing"), and parser-captured booking data such as
total_price/price_currency (which /inbox uses to auto-create the expense),
booking_time and operator.
"""

from __future__ import annotations

from datetime import UTC, date, datetime
from typing import Any

import pytest
from sqlalchemy.ext.asyncio import AsyncSession

from trip_tracker.models.segment import Segment
from trip_tracker.models.trip import Trip
from trip_tracker.models.trip_traveler import TripTraveler
from trip_tracker.models.user import User
from trip_tracker.routes.segments import FORM_BY_TYPE, FORM_DETAIL_KEYS, _shape_payload

_AWARD = {
    "program": "Marriott Bonvoy",
    "points_spent": 30000,
    "cash_copay_minor": 0,
    "cash_copay_currency": "USD",
}
_BLANK_AWARD = {
    "award_program": "",
    "award_points_spent": "",
    "award_cash_copay_minor": "",
    "award_cash_copay_currency": "USD",
    "award_cash_equivalent_minor": "",
    "award_cash_equivalent_currency": "USD",
}


async def _seed(db: AsyncSession, seg_type: str, details: dict[str, Any]) -> tuple[User, Segment]:
    user = User(oidc_subject="pd", email="pd@x.com", display_name="pd")
    db.add(user)
    await db.flush()
    trip = Trip(
        title="T", start_date=date(2026, 6, 1), end_date=date(2026, 6, 5), created_by=user.id
    )
    db.add(trip)
    await db.flush()
    db.add(TripTraveler(trip_id=trip.id, user_id=user.id, role="owner"))
    seg = Segment(
        trip_id=trip.id,
        owner_user_id=user.id,
        type=seg_type,
        status="confirmed",
        start_at=datetime(2026, 6, 1, 15, tzinfo=UTC),
        start_tz="UTC",
        start_location={"name": "Origin"},
        end_location={"name": "Destination"},
        details=details,
        parse_source="json-ld",
        parse_confidence=0.95,
    )
    db.add(seg)
    await db.commit()
    return user, seg


async def _post_edit(factory, user: User, seg: Segment, data: dict[str, str]) -> None:
    async with factory(user) as client:
        r = await client.post(
            f"/trips/{seg.trip_id}/segments/{seg.id}",
            data={"status": "confirmed", "start_tz": "UTC", **data},
            follow_redirects=False,
        )
    assert r.status_code == 303, r.text[:400]


def _lodging_edit(**extra: str) -> dict[str, str]:
    return {
        "type": "lodging",
        "start_local": "2026-06-02T15:00",
        "hotel_name": "Hotel Lutetia",
        **_BLANK_AWARD,
        **extra,
    }


# --- award ------------------------------------------------------------------


@pytest.mark.asyncio
async def test_blank_award_inputs_keep_stored_award(
    db_session: AsyncSession, authenticated_client_factory
) -> None:
    user, seg = await _seed(db_session, "lodging", {"award": _AWARD})

    await _post_edit(authenticated_client_factory, user, seg, _lodging_edit())

    await db_session.refresh(seg)
    assert seg.details["award"] == _AWARD


@pytest.mark.asyncio
async def test_clear_award_still_removes_it(
    db_session: AsyncSession, authenticated_client_factory
) -> None:
    user, seg = await _seed(db_session, "lodging", {"award": _AWARD})

    await _post_edit(authenticated_client_factory, user, seg, _lodging_edit(clear_award="1"))

    await db_session.refresh(seg)
    assert "award" not in seg.details


@pytest.mark.asyncio
async def test_new_award_values_replace_stored(
    db_session: AsyncSession, authenticated_client_factory
) -> None:
    user, seg = await _seed(db_session, "lodging", {"award": _AWARD})

    await _post_edit(
        authenticated_client_factory,
        user,
        seg,
        _lodging_edit(award_program="Hyatt World of Hyatt", award_points_spent="12000"),
    )

    await db_session.refresh(seg)
    assert seg.details["award"]["program"] == "Hyatt World of Hyatt"
    assert seg.details["award"]["points_spent"] == 12000


# --- parser-captured details ---------------------------------------------------

_PARSED = {
    "total_price": 129.5,
    "price_currency": "EUR",
    "booking_time": "2026-05-01T10:00:00+00:00",
    "operator": "SNCF Voyageurs TGV INOUI",
}


@pytest.mark.asyncio
async def test_edit_keeps_details_the_form_does_not_own(
    db_session: AsyncSession, authenticated_client_factory
) -> None:
    user, seg = await _seed(
        db_session, "train", {**_PARSED, "train_number": "8536", "seat": "42", "notes": "old"}
    )

    await _post_edit(
        authenticated_client_factory,
        user,
        seg,
        {
            "type": "train",
            "start_local": "2026-06-01T15:00",
            "origin_station": "Paris Gare de Lyon",
            "destination_station": "Lyon Part-Dieu",
            "train_number": "8540",  # changed
            "seat": "",  # cleared
            "notes": "",  # cleared
        },
    )

    await db_session.refresh(seg)
    assert seg.details == {**_PARSED, "train_number": "8540"}


# --- guard: FORM_DETAIL_KEYS matches what _shape_payload can write -------------

_FILLED = {
    "flight": {"flight_number": "AF1", "seat": "1A"},
    "lodging": {"hotel_name": "H", "room_type": "King"},
    "car": {"pickup_location": "P", "dropoff_location": "D", "car_class": "SUV"},
    "train": {"origin_station": "O", "destination_station": "D", "train_number": "1", "seat": "2"},
    "transfer": {"pickup_location": "P", "dropoff_location": "D"},
    "activity": {"venue_name": "V"},
}


@pytest.mark.parametrize("seg_type", sorted(FORM_BY_TYPE))
def test_form_detail_keys_cover_every_key_the_form_writes(seg_type: str) -> None:
    """If a form field gains a details key, FORM_DETAIL_KEYS must list it, or
    clearing that field on edit would silently keep the old value."""
    form = FORM_BY_TYPE[seg_type].model_validate(
        {
            "trip_selector": {"new_trip_title": "T"},
            "start_local": "2026-06-01T09:00",
            "start_tz": "UTC",
            "notes": "n",
            **_FILLED[seg_type],
        }
    )
    _start, _end, details = _shape_payload(form)
    assert set(details) <= FORM_DETAIL_KEYS[seg_type]
    assert set(details) == FORM_DETAIL_KEYS[seg_type]  # every owned key is writable
