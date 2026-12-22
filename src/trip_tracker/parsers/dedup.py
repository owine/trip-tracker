"""Dedup gate: find existing Segment matching a SegmentDraft.

Match rules in priority order:
  1. Strong:  (provider_normalized, confirmation_number) — both non-null.
  2. Medium (transit):  type + start_at±N min + IATA pair.
  3. Medium (lodging):  type='lodging' + date(start_at) + hotel name CI.
  4. No match below medium. Fuzzy provider matching deliberately excluded.

`check_draft` first looks for the same type and booking code, to tell a ticket
that was exchanged (other seats, or another departure on the same route) from a
re-forwarded one or another leg of the booking.

Match candidates are scoped to owner_user_id and exclude cancelled segments.
"""

from __future__ import annotations

import json
import re
import unicodedata
import uuid
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any, Literal
from zoneinfo import ZoneInfo

from sqlalchemy import func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from trip_tracker.models.segment import Segment
from trip_tracker.parsers.base import SegmentDraft
from trip_tracker.parsers.enrich import get_airport, haversine_km

_MEDIUM_TIME_WINDOW_MIN = 30  # tunable; make configurable via Settings if churned

_SAME_CITY_AIRPORTS_KM = 100

_SEAT = re.compile(r"\b\d+[A-Z]?\b")

_TRANSIT_TYPES = frozenset({"flight", "train", "transfer"})


def _normalize_provider(value: str | None) -> str | None:
    if value is None:
        return None
    cleaned = value.strip().lower()
    return cleaned or None


async def _strong_match(
    db: AsyncSession,
    owner_user_id: uuid.UUID,
    draft: SegmentDraft,
) -> Segment | None:
    if not draft.confirmation_number:
        return None
    provider_norm = _normalize_provider(draft.provider)
    if not provider_norm:
        return None
    stmt = (
        select(Segment)
        .where(
            Segment.owner_user_id == owner_user_id,
            Segment.status != "cancelled",
            Segment.confirmation_number == draft.confirmation_number,
            func.lower(func.trim(Segment.provider)) == provider_norm,
        )
        .limit(1)
    )
    return (await db.execute(stmt)).scalar_one_or_none()


async def _medium_transit_match(
    db: AsyncSession,
    owner_user_id: uuid.UUID,
    draft: SegmentDraft,
) -> Segment | None:
    if draft.type not in _TRANSIT_TYPES:
        return None
    start_iata = (draft.start_location or {}).get("iata")
    end_iata = (draft.end_location or {}).get("iata")
    if not (start_iata and end_iata):
        return None
    window = timedelta(minutes=_MEDIUM_TIME_WINDOW_MIN)
    stmt = (
        select(Segment)
        .where(
            Segment.owner_user_id == owner_user_id,
            Segment.status != "cancelled",
            Segment.type == draft.type,
            Segment.start_at.between(draft.start_at - window, draft.start_at + window),
            Segment.start_location["iata"].astext == start_iata,
            Segment.end_location["iata"].astext == end_iata,
        )
        .limit(1)
    )
    return (await db.execute(stmt)).scalar_one_or_none()


async def _medium_lodging_match(
    db: AsyncSession,
    owner_user_id: uuid.UUID,
    draft: SegmentDraft,
) -> Segment | None:
    if draft.type != "lodging":
        return None
    name = (draft.start_location or {}).get("name")
    if not name:
        return None
    stmt = (
        select(Segment)
        .where(
            Segment.owner_user_id == owner_user_id,
            Segment.status != "cancelled",
            Segment.type == "lodging",
            func.date(Segment.start_at) == draft.start_at.date(),
            func.lower(Segment.start_location["name"].astext) == name.strip().lower(),
        )
        .limit(1)
    )
    return (await db.execute(stmt)).scalar_one_or_none()


async def _medium_match(
    db: AsyncSession, owner_user_id: uuid.UUID, draft: SegmentDraft
) -> Segment | None:
    if hit := await _medium_transit_match(db, owner_user_id, draft):
        return hit
    return await _medium_lodging_match(db, owner_user_id, draft)


async def find_existing_segment(
    db: AsyncSession,
    owner_user_id: uuid.UUID,
    draft: SegmentDraft,
) -> Segment | None:
    """Return the first existing Segment matching draft, or None."""
    if hit := await _strong_match(db, owner_user_id, draft):
        return hit
    return await _medium_match(db, owner_user_id, draft)


@dataclass(frozen=True, slots=True)
class DedupVerdict:
    kind: Literal["fresh", "duplicate", "replacement"]
    existing: Segment | None = None


def _seat_details(details: dict[str, Any] | None) -> list[Any]:
    return [v for k, v in (details or {}).items() if "seat" in k.lower() and v]


def describe_seats(details: dict[str, Any] | None) -> str:
    """The seats as text for the inbox, whichever shape the parser gave them."""

    def text(value: Any) -> str:
        if isinstance(value, list):
            return "; ".join(text(v) for v in value)
        if isinstance(value, dict):
            return ", ".join(f"{k} {v}" for k, v in value.items())
        return str(value)

    return ", ".join(text(v) for v in _seat_details(details))


def _same_seats(a: dict[str, Any] | None, b: dict[str, Any] | None) -> bool | None:
    """None if either has no seat numbers.

    The LLM words the same seats differently each time, with or without the
    carriage, so compare only the numbers and accept one set within the other.
    """
    seats_a, seats_b = (
        set(_SEAT.findall(json.dumps(_seat_details(d), default=str).upper())) for d in (a, b)
    )
    if not (seats_a and seats_b):
        return None
    return seats_a <= seats_b or seats_b <= seats_a


def _utc(value: datetime) -> datetime:
    return value.replace(tzinfo=UTC) if value.tzinfo is None else value.astimezone(UTC)


def _local(value: datetime, tz: str) -> datetime:
    """The time in that zone."""
    try:
        zone = ZoneInfo(tz)
    except (ValueError, OSError, KeyError):  # the LLM can name one that doesn't exist
        zone = ZoneInfo("UTC")
    return _utc(value).astimezone(zone)


def describe_local_start(segment: Segment | SegmentDraft) -> str:
    """The local start time as text for the inbox."""
    local = _local(segment.start_at, segment.start_tz)
    return f"{local:%Y-%m-%d %H:%M} ({local.tzinfo})"


def _same_departure(a: Segment | SegmentDraft, b: Segment | SegmentDraft) -> bool:
    local_a, local_b = (_local(s.start_at, s.start_tz).replace(tzinfo=None) for s in (a, b))
    if a.type == "lodging":  # emails for one stay give different check-in times
        return local_a.date() == local_b.date()
    window = timedelta(minutes=_MEDIUM_TIME_WINDOW_MIN)
    if abs(_utc(a.start_at) - _utc(b.start_at)) <= window:
        return True
    # Segments from vendor packs may have been saved with the local time as UTC.
    if (a.start_tz == "UTC") == (b.start_tz == "UTC"):
        return False
    return abs(local_a - local_b) <= window


def _place_names(place: dict[str, Any]) -> list[str]:
    """City and name, without case, accents or punctuation."""
    names = []
    for value in (place.get("city"), place.get("name")):
        text = unicodedata.normalize("NFKD", str(value or "")).casefold()
        text = "".join(c for c in text if not unicodedata.combining(c))
        if words := re.findall(r"\w+", text):
            names.append(" ".join(words))
    return names


def _same_place(a: dict[str, Any] | None, b: dict[str, Any] | None) -> bool | None:
    """None if there's nothing to compare. Airports of one city are the same
    place, and so are "Paris" and "Paris Gare de Lyon"."""
    a, b = a or {}, b or {}
    if a.get("iata") and b.get("iata"):
        codes = [str(p["iata"]).strip().upper() for p in (a, b)]
        if codes[0] == codes[1]:
            return True
        airports = [get_airport(code) for code in codes]
        if airports[0] and airports[1]:
            points = [(p.lat, p.lon) for p in airports if p]
            return haversine_km(points[0], points[1]) <= _SAME_CITY_AIRPORTS_KM
        return False
    names_a, names_b = _place_names(a), _place_names(b)
    if not (names_a and names_b):
        return None
    return any(
        f"{x} ".startswith(f"{y} ") or f"{y} ".startswith(f"{x} ") for x in names_a for y in names_b
    )


def _other_route(a: Segment | SegmentDraft, b: Segment | SegmentDraft) -> bool:
    """True only if a known place differs."""
    if _same_place(a.start_location, b.start_location) is False:
        return True
    return a.type in _TRANSIT_TYPES and _same_place(a.end_location, b.end_location) is False


async def _same_booking(
    db: AsyncSession, owner_user_id: uuid.UUID, booked: Segment | SegmentDraft
) -> list[Segment]:
    """Segments with the same type and booking code, whatever the provider is
    called, nearest start first. Includes ones that were replaced, and `booked`
    itself if it's a saved segment."""
    code = (booked.confirmation_number or "").strip().lower()
    if not code:
        return []
    stmt = (
        select(Segment)
        .where(
            Segment.owner_user_id == owner_user_id,
            or_(Segment.status != "cancelled", Segment.superseded_by.is_not(None)),
            Segment.type == booked.type,
            func.lower(func.trim(Segment.confirmation_number)) == code,
        )
        .order_by(Segment.created_at, Segment.id)
    )
    start = _utc(booked.start_at)
    return sorted((await db.execute(stmt)).scalars(), key=lambda s: abs(_utc(s.start_at) - start))


async def find_replaceable(db: AsyncSession, segment: Segment) -> list[Segment]:
    """Older segments from other emails that `segment` may replace: those with
    the same departure, or else those on the same route."""
    if segment.status == "cancelled":
        return []
    older = [
        s
        for s in await _same_booking(db, segment.owner_user_id, segment)
        if s.status != "cancelled"
        and s.raw_email_id != segment.raw_email_id
        and s.created_at < segment.created_at
    ]
    if same := [s for s in older if _same_departure(s, segment)]:
        return [s for s in same if _same_seats(s.details, segment.details) is not True]
    return [s for s in older if not _other_route(s, segment)]


async def check_draft(
    db: AsyncSession, owner_user_id: uuid.UUID, draft: SegmentDraft
) -> DedupVerdict:
    """Is the draft new, already saved, or possibly a newer version of a saved one?"""
    booking = await _same_booking(db, owner_user_id, draft)
    active = [s for s in booking if s.status != "cancelled"]
    same_departure = [s for s in active if _same_departure(s, draft)]
    same_seats = [_same_seats(s.details, draft.details) for s in same_departure]
    if True in same_seats:
        return DedupVerdict("duplicate", same_departure[same_seats.index(True)])

    # The old ticket again, after it was replaced.
    for s in booking:
        if s.status == "cancelled" and _same_departure(s, draft):
            seats = _same_seats(s.details, draft.details)
            if seats or (seats is None and not same_departure):
                return DedupVerdict("duplicate", s)

    if False in same_seats:
        return DedupVerdict("replacement", same_departure[same_seats.index(False)])
    if same_departure:
        if existing := await find_existing_segment(db, owner_user_id, draft):
            return DedupVerdict("duplicate", existing)
        # Nothing to tell the two apart by.
        return DedupVerdict("replacement", same_departure[0])

    if same_route := [s for s in active if not _other_route(s, draft)]:
        return DedupVerdict("replacement", same_route[0])
    # With other legs saved, the booking code alone doesn't make this one a duplicate.
    existing = await (_medium_match if active else find_existing_segment)(db, owner_user_id, draft)
    return DedupVerdict("duplicate", existing) if existing else DedupVerdict("fresh")
