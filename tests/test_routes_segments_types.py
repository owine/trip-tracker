"""Create + edit round trips for the non-flight/lodging segment types.

Characterizes ``routes/segments.py::_shape_payload`` (form -> jsonb columns)
and ``_segment_to_form_values`` (row -> edit-form prefill) for car, train,
transfer and activity, plus the create/update error branches.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import UTC, date, datetime
from typing import Any

import pytest
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from trip_tracker.models.segment import Segment
from trip_tracker.models.trip import Trip
from trip_tracker.models.trip_traveler import TripTraveler
from trip_tracker.models.user import User

# --------------------------------------------------------------------------- helpers


async def _user(db: AsyncSession, sub: str = "seg-types") -> User:
    u = User(oidc_subject=sub, email=f"{sub}@x.com", display_name=sub)
    db.add(u)
    await db.commit()
    return u


async def _trip(db: AsyncSession, owner: User, start: date, end: date, title: str = "T") -> Trip:
    trip = Trip(title=title, start_date=start, end_date=end, created_by=owner.id)
    db.add(trip)
    await db.flush()
    db.add(TripTraveler(trip_id=trip.id, user_id=owner.id, role="owner"))
    await db.commit()
    return trip


def _input_value(html: str, name: str) -> str:
    """Value attribute of the single ``<input name=...>`` in the page."""
    matches = re.findall(rf'<input[^>]*\bname="{name}"[^>]*\bvalue="([^"]*)"', html, re.DOTALL)
    assert len(matches) == 1, f"expected one input named {name!r}, got {matches!r}"
    return matches[0]


def _textarea(html: str, name: str) -> str:
    m = re.search(rf'<textarea[^>]*\bname="{name}"[^>]*>(.*?)</textarea>', html, re.DOTALL)
    assert m, f"no textarea named {name!r}"
    return m.group(1)


def _selected_option(html: str, name: str) -> str | None:
    """Value of the ``selected`` option inside ``<select name=...>``."""
    m = re.search(rf'<select[^>]*\bname="{name}"[^>]*>(.*?)</select>', html, re.DOTALL)
    assert m, f"no select named {name!r}"
    sel = re.findall(r'<option value="([^"]*)"\s+selected>', m.group(1))
    assert len(sel) <= 1, sel
    return sel[0] if sel else None


# --------------------------------------------------------------------------- cases


@dataclass(frozen=True)
class TypeCase:
    type: str
    create_fields: dict[str, str]
    start_location: dict[str, Any] | None
    end_location: dict[str, Any] | None
    details: dict[str, Any]
    primary_destination: str | None
    # Inputs expected to be prefilled on the edit page (name -> value).
    prefill: dict[str, str]
    edit_fields: dict[str, str]
    edited_start_location: dict[str, Any] | None
    edited_end_location: dict[str, Any] | None
    edited_details: dict[str, Any]


CASES = [
    TypeCase(
        type="car",
        create_fields={
            "pickup_location": "Hertz SFO",
            "pickup_city": "San Francisco",
            "dropoff_location": "Hertz LAX",
            "dropoff_city": "Los Angeles",
            "car_class": "Midsize SUV",
        },
        start_location={"name": "Hertz SFO", "city": "San Francisco"},
        end_location={"name": "Hertz LAX", "city": "Los Angeles"},
        details={"car_class": "Midsize SUV", "notes": "Bring licence"},
        primary_destination="San Francisco",  # car: start side wins
        prefill={
            "pickup_location": "Hertz SFO",
            "pickup_city": "San Francisco",
            "dropoff_location": "Hertz LAX",
            "dropoff_city": "Los Angeles",
            "car_class": "Midsize SUV",
        },
        edit_fields={
            "pickup_location": "Avis SFO",
            "pickup_city": "",  # cleared -> key dropped
            "dropoff_location": "Avis SAN",
            "dropoff_city": "San Diego",
            "car_class": "",  # cleared -> key dropped
        },
        edited_start_location={"name": "Avis SFO"},
        edited_end_location={"name": "Avis SAN", "city": "San Diego"},
        edited_details={"notes": "Bring licence"},
    ),
    TypeCase(
        type="train",
        create_fields={
            "train_number": "ICE 123",
            "origin_station": "Berlin Hbf",
            "destination_station": "München Hbf",
            "seat": "Car 7 Seat 42",
        },
        start_location={"name": "Berlin Hbf"},
        end_location={"name": "München Hbf"},
        details={"train_number": "ICE 123", "seat": "Car 7 Seat 42", "notes": "Bring licence"},
        primary_destination=None,  # train locations carry no city
        prefill={
            "train_number": "ICE 123",
            "origin_station": "Berlin Hbf",
            "destination_station": "München Hbf",
            "seat": "Car 7 Seat 42",
        },
        edit_fields={
            "train_number": "ICE 555",
            "origin_station": "Hamburg Hbf",
            "destination_station": "Köln Hbf",
            "seat": "",
        },
        edited_start_location={"name": "Hamburg Hbf"},
        edited_end_location={"name": "Köln Hbf"},
        edited_details={"train_number": "ICE 555", "notes": "Bring licence"},
    ),
    TypeCase(
        type="transfer",
        create_fields={
            "pickup_location": "CDG Terminal 2E",
            "dropoff_location": "Hotel Le Marais",
        },
        start_location={"name": "CDG Terminal 2E"},
        end_location={"name": "Hotel Le Marais"},
        details={"notes": "Bring licence"},
        primary_destination=None,
        prefill={
            "pickup_location": "CDG Terminal 2E",
            "dropoff_location": "Hotel Le Marais",
        },
        edit_fields={
            "pickup_location": "Gare du Nord",
            "dropoff_location": "Hotel Bastille",
        },
        edited_start_location={"name": "Gare du Nord"},
        edited_end_location={"name": "Hotel Bastille"},
        edited_details={"notes": "Bring licence"},
    ),
    TypeCase(
        type="activity",
        create_fields={
            "venue_name": "Louvre",
            "address": "Rue de Rivoli",
            "city": "Paris",
        },
        start_location={"name": "Louvre", "address": "Rue de Rivoli", "city": "Paris"},
        end_location=None,  # activity never has an end location
        details={"notes": "Bring licence"},
        primary_destination="Paris",
        prefill={
            "venue_name": "Louvre",
            "address": "Rue de Rivoli",
            "city": "Paris",
        },
        edit_fields={
            "venue_name": "Musée d'Orsay",
            "address": "",
            "city": "Paris",
        },
        edited_start_location={"name": "Musée d'Orsay", "city": "Paris"},
        edited_end_location=None,
        edited_details={"notes": "Bring licence"},
    ),
]


def _common_create(case: TypeCase) -> dict[str, str]:
    return {
        "type": case.type,
        "trip_selector_new_trip_title": f"  {case.type} trip  ",
        "status": "tentative",
        "provider": "Acme",
        "confirmation_number": "CONF1",
        "start_local": "2026-07-10T09:30",
        "start_tz": "Europe/Paris",  # UTC+2 in July
        "end_local": "2026-07-12T18:15",
        "end_tz": "America/New_York",  # UTC-4 in July
        "notes": "Bring licence",
        **case.create_fields,
    }


# --------------------------------------------------------------------------- round trips


@pytest.mark.asyncio
@pytest.mark.parametrize("case", CASES, ids=[c.type for c in CASES])
async def test_create_edit_round_trip(
    case: TypeCase, db_session: AsyncSession, authenticated_client_factory
) -> None:
    user = await _user(db_session)

    # ---- create (new trip) ------------------------------------------------
    async with authenticated_client_factory(user) as client:
        r = await client.post("/segments", data=_common_create(case), follow_redirects=False)
    assert r.status_code == 303

    trip = (await db_session.execute(select(Trip))).scalar_one()
    assert r.headers["location"] == f"/trips/{trip.id}"
    assert trip.title == f"{case.type} trip"  # stripped
    assert trip.start_date == date(2026, 7, 10)
    assert trip.end_date == date(2026, 7, 12)
    assert trip.primary_destination == case.primary_destination
    traveler = (await db_session.execute(select(TripTraveler))).scalar_one()
    assert (traveler.user_id, traveler.role) == (user.id, "owner")

    seg = (await db_session.execute(select(Segment))).scalar_one()
    assert seg.type == case.type
    assert seg.trip_id == trip.id
    assert seg.owner_user_id == user.id
    assert seg.status == "tentative"
    assert seg.provider == "Acme"
    assert seg.confirmation_number == "CONF1"
    assert seg.start_at == datetime(2026, 7, 10, 7, 30, tzinfo=UTC)
    assert seg.start_tz == "Europe/Paris"
    assert seg.end_at == datetime(2026, 7, 12, 22, 15, tzinfo=UTC)
    assert seg.end_tz == "America/New_York"
    assert seg.start_location == case.start_location
    assert seg.end_location == case.end_location
    assert seg.details == case.details
    assert seg.parse_source == "manual"

    # ---- edit form prefill ------------------------------------------------
    async with authenticated_client_factory(user) as client:
        r = await client.get(f"/trips/{trip.id}/segments/{seg.id}/edit")
    assert r.status_code == 200
    html = r.text
    assert f'action="/trips/{trip.id}/segments/{seg.id}"' in html
    assert f'<input type="hidden" name="type" value="{case.type}">' in html
    for name, value in case.prefill.items():
        assert _input_value(html, name) == value, name
    assert _input_value(html, "provider") == "Acme"
    assert _input_value(html, "confirmation_number") == "CONF1"
    # Local wall-clock times round-trip back from UTC through each tz.
    assert _input_value(html, "start_local") == "2026-07-10T09:30"
    assert _input_value(html, "end_local") == "2026-07-12T18:15"
    assert _selected_option(html, "start_tz") == "Europe/Paris"
    assert _selected_option(html, "end_tz") == "America/New_York"
    assert _selected_option(html, "status") == "tentative"
    assert _selected_option(html, "trip_selector_existing_trip_id") == str(trip.id)
    assert _textarea(html, "notes") == "Bring licence"

    # ---- edit (update) ----------------------------------------------------
    edit = {
        "type": case.type,
        # Ignored by update: edits never re-route a segment to another trip.
        "trip_selector_new_trip_title": "Should be ignored",
        "status": "confirmed",
        "provider": "Other Co",
        "confirmation_number": "CONF2",
        # Earlier start + later end widen the trip on both sides.
        "start_local": "2026-07-08T08:00",
        "start_tz": "UTC",
        "end_local": "2026-07-14T20:00",
        "end_tz": "UTC",
        "notes": "Bring licence",
        **case.edit_fields,
    }
    async with authenticated_client_factory(user) as client:
        r = await client.post(
            f"/trips/{trip.id}/segments/{seg.id}", data=edit, follow_redirects=False
        )
    assert r.status_code == 303
    assert r.headers["location"] == f"/trips/{trip.id}"

    await db_session.refresh(seg)
    await db_session.refresh(trip)
    assert seg.trip_id == trip.id
    assert seg.status == "confirmed"
    assert seg.provider == "Other Co"
    assert seg.confirmation_number == "CONF2"
    assert seg.start_at == datetime(2026, 7, 8, 8, 0, tzinfo=UTC)
    assert seg.end_at == datetime(2026, 7, 14, 20, 0, tzinfo=UTC)
    assert (seg.start_tz, seg.end_tz) == ("UTC", "UTC")
    assert seg.start_location == case.edited_start_location
    assert seg.end_location == case.edited_end_location
    assert seg.details == case.edited_details
    assert (trip.start_date, trip.end_date) == (date(2026, 7, 8), date(2026, 7, 14))
    assert (await db_session.execute(select(func.count()).select_from(Trip))).scalar_one() == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("case", CASES, ids=[c.type for c in CASES])
async def test_new_segment_form_renders_blank_per_type(
    case: TypeCase, db_session: AsyncSession, authenticated_client_factory
) -> None:
    user = await _user(db_session)
    trip = await _trip(db_session, user, date(2026, 7, 1), date(2026, 7, 20), title="Summer")
    async with authenticated_client_factory(user) as client:
        r = await client.get("/segments/new", params={"type": case.type})
    assert r.status_code == 200
    html = r.text
    assert 'action="/segments"' in html
    assert f'<input type="hidden" name="type" value="{case.type}">' in html
    for name in case.prefill:
        assert _input_value(html, name) == "", name
    # The user's trips are offered, none preselected.
    assert f'<option value="{trip.id}"' in html
    assert _selected_option(html, "trip_selector_existing_trip_id") is None


# --------------------------------------------------------------------------- error branches


def _car_form(**overrides: str) -> dict[str, str]:
    return {
        "type": "car",
        "status": "confirmed",
        "start_local": "2026-07-10T09:30",
        "start_tz": "UTC",
        "pickup_location": "Hertz SFO",
        "dropoff_location": "Hertz LAX",
        **overrides,
    }


async def _seed_car(db: AsyncSession, owner: User, trip: Trip) -> Segment:
    seg = Segment(
        trip_id=trip.id,
        owner_user_id=owner.id,
        type="car",
        status="confirmed",
        start_at=datetime(2026, 7, 10, 9, 30, tzinfo=UTC),
        start_tz="UTC",
        start_location={"name": "Hertz SFO"},
        end_location={"name": "Hertz LAX"},
        details={"car_class": "Compact"},
        parse_source="manual",
        parse_confidence=1.0,
    )
    db.add(seg)
    await db.commit()
    return seg


@pytest.mark.asyncio
async def test_new_segment_form_unknown_type_400(
    db_session: AsyncSession, authenticated_client_factory
) -> None:
    user = await _user(db_session)
    async with authenticated_client_factory(user) as client:
        r = await client.get("/segments/new", params={"type": "boat"})
    assert r.status_code == 400
    assert "unknown segment type" in r.text


@pytest.mark.asyncio
async def test_create_segment_unknown_type_400(
    db_session: AsyncSession, authenticated_client_factory
) -> None:
    user = await _user(db_session)
    async with authenticated_client_factory(user) as client:
        r = await client.post(
            "/segments",
            data=_car_form(type="boat", trip_selector_new_trip_title="X"),
            follow_redirects=False,
        )
    assert r.status_code == 400
    assert "unknown segment type" in r.text
    assert (await db_session.execute(select(func.count()).select_from(Segment))).scalar_one() == 0


@pytest.mark.asyncio
async def test_create_segment_validation_error_rerenders_form(
    db_session: AsyncSession, authenticated_client_factory
) -> None:
    user = await _user(db_session)
    form = _car_form(trip_selector_new_trip_title="Road trip", car_class="Fullsize")
    del form["dropoff_location"]  # required for car
    async with authenticated_client_factory(user) as client:
        r = await client.post("/segments", data=form, follow_redirects=False)
    assert r.status_code == 200
    assert "dropoff_location" in r.text  # pydantic error surfaced in errors._form
    assert "New" in r.text
    # Submitted values are echoed back so the user doesn't lose input.
    assert _input_value(r.text, "pickup_location") == "Hertz SFO"
    assert _input_value(r.text, "car_class") == "Fullsize"
    assert (await db_session.execute(select(func.count()).select_from(Trip))).scalar_one() == 0
    assert (await db_session.execute(select(func.count()).select_from(Segment))).scalar_one() == 0


@pytest.mark.asyncio
async def test_create_segment_on_foreign_trip_404(
    db_session: AsyncSession, authenticated_client_factory
) -> None:
    owner = await _user(db_session, "owner")
    other = await _user(db_session, "other")
    trip = await _trip(db_session, owner, date(2026, 7, 1), date(2026, 7, 20))
    async with authenticated_client_factory(other) as client:
        r = await client.post(
            "/segments",
            data=_car_form(trip_selector_existing_trip_id=str(trip.id)),
            follow_redirects=False,
        )
    assert r.status_code == 404
    assert (await db_session.execute(select(func.count()).select_from(Segment))).scalar_one() == 0


@pytest.mark.asyncio
async def test_create_segment_inside_existing_trip_keeps_dates(
    db_session: AsyncSession, authenticated_client_factory
) -> None:
    user = await _user(db_session)
    trip = await _trip(db_session, user, date(2026, 7, 1), date(2026, 7, 20))
    async with authenticated_client_factory(user) as client:
        r = await client.post(
            "/segments",
            data=_car_form(trip_selector_existing_trip_id=str(trip.id)),
            follow_redirects=False,
        )
    assert r.status_code == 303
    await db_session.refresh(trip)
    assert (trip.start_date, trip.end_date) == (date(2026, 7, 1), date(2026, 7, 20))
    seg = (await db_session.execute(select(Segment))).scalar_one()
    assert seg.trip_id == trip.id
    assert seg.end_at is None
    assert seg.end_tz is None
    assert seg.details == {}  # no notes, no car_class


@pytest.mark.asyncio
async def test_update_segment_type_change_rejected(
    db_session: AsyncSession, authenticated_client_factory
) -> None:
    user = await _user(db_session)
    trip = await _trip(db_session, user, date(2026, 7, 1), date(2026, 7, 20))
    seg = await _seed_car(db_session, user, trip)
    async with authenticated_client_factory(user) as client:
        r = await client.post(
            f"/trips/{trip.id}/segments/{seg.id}",
            data={**_car_form(), "type": "transfer"},
            follow_redirects=False,
        )
    assert r.status_code == 400
    assert "segment type immutable" in r.text
    await db_session.refresh(seg)
    assert seg.type == "car"


@pytest.mark.asyncio
async def test_update_segment_validation_error_rerenders_form(
    db_session: AsyncSession, authenticated_client_factory
) -> None:
    user = await _user(db_session)
    trip = await _trip(db_session, user, date(2026, 7, 1), date(2026, 7, 20))
    seg = await _seed_car(db_session, user, trip)
    async with authenticated_client_factory(user) as client:
        r = await client.post(
            f"/trips/{trip.id}/segments/{seg.id}",
            data=_car_form(pickup_location="", car_class="Luxury"),
            follow_redirects=False,
        )
    assert r.status_code == 200
    assert "pickup_location" in r.text
    assert f'action="/trips/{trip.id}/segments/{seg.id}"' in r.text
    assert _input_value(r.text, "car_class") == "Luxury"
    await db_session.refresh(seg)
    assert seg.start_location == {"name": "Hertz SFO"}
    assert seg.details == {"car_class": "Compact"}


@pytest.mark.asyncio
async def test_update_segment_inside_trip_keeps_dates(
    db_session: AsyncSession, authenticated_client_factory
) -> None:
    user = await _user(db_session)
    trip = await _trip(db_session, user, date(2026, 7, 1), date(2026, 7, 20))
    seg = await _seed_car(db_session, user, trip)
    async with authenticated_client_factory(user) as client:
        r = await client.post(
            f"/trips/{trip.id}/segments/{seg.id}",
            data=_car_form(start_local="2026-07-11T10:00"),
            follow_redirects=False,
        )
    assert r.status_code == 303
    await db_session.refresh(seg)
    await db_session.refresh(trip)
    assert seg.start_at == datetime(2026, 7, 11, 10, 0, tzinfo=UTC)
    assert seg.details == {}  # car_class not resubmitted -> dropped
    assert (trip.start_date, trip.end_date) == (date(2026, 7, 1), date(2026, 7, 20))


@pytest.mark.asyncio
async def test_award_programs_autocomplete_caps_at_20(
    db_session: AsyncSession, authenticated_client_factory
) -> None:
    user = await _user(db_session)
    trip = await _trip(db_session, user, date(2026, 7, 1), date(2026, 7, 20))
    programs = [f"Program {i:02d}" for i in range(25)]
    for p in programs:
        db_session.add(
            Segment(
                trip_id=trip.id,
                owner_user_id=user.id,
                type="flight",
                status="confirmed",
                start_at=datetime(2026, 7, 10, 9, 30, tzinfo=UTC),
                start_tz="UTC",
                details={"award": {"program": p, "points_spent": 1}},
                parse_source="manual",
                parse_confidence=1.0,
            )
        )
    await db_session.commit()
    async with authenticated_client_factory(user) as client:
        r = await client.get("/segments/award-programs.json")
    assert r.status_code == 200
    got = r.json()
    assert len(got) == 20
    assert len(set(got)) == 20
    assert set(got) <= set(programs)
