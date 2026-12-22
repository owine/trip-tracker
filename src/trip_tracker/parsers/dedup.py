"""Dedup gate: find existing Segment matching a SegmentDraft.

Match rules in priority order:
  1. Strong:  (provider_normalized, confirmation_number) — both non-null.
  2. Medium (transit):  type + start_at±N min + IATA pair.
  3. Medium (lodging):  type='lodging' + date(start_at) + hotel name CI.
  4. No match below medium. Fuzzy provider matching deliberately excluded.

`check_draft` first looks for the same booking code and departure, to tell a
ticket that was exchanged (other seats, say) from a re-forwarded one.

Match candidates are scoped to owner_user_id and exclude cancelled segments.
"""

from __future__ import annotations

import json
import re
import uuid
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any, Literal
from zoneinfo import ZoneInfo

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from trip_tracker.models.segment import Segment
from trip_tracker.parsers.base import SegmentDraft

_MEDIUM_TIME_WINDOW_MIN = 30  # tunable; make configurable via Settings if churned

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


async def find_existing_segment(
    db: AsyncSession,
    owner_user_id: uuid.UUID,
    draft: SegmentDraft,
) -> Segment | None:
    """Return the first existing Segment matching draft, or None."""
    if hit := await _strong_match(db, owner_user_id, draft):
        return hit
    if hit := await _medium_transit_match(db, owner_user_id, draft):
        return hit
    if hit := await _medium_lodging_match(db, owner_user_id, draft):
        return hit
    return None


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
    """Wall-clock time, without a timezone."""
    try:
        zone = ZoneInfo(tz)
    except (ValueError, OSError, KeyError):  # the LLM can name one that doesn't exist
        zone = ZoneInfo("UTC")
    return _utc(value).astimezone(zone).replace(tzinfo=None)


def _same_departure(a: Segment | SegmentDraft, b: Segment | SegmentDraft) -> bool:
    window = timedelta(minutes=_MEDIUM_TIME_WINDOW_MIN)
    if abs(_utc(a.start_at) - _utc(b.start_at)) <= window:
        return True
    # Some vendor packs store the local time as UTC.
    if (a.start_tz == "UTC") == (b.start_tz == "UTC"):
        return False
    return abs(_local(a.start_at, a.start_tz) - _local(b.start_at, b.start_tz)) <= window


async def find_same_departures(
    db: AsyncSession, owner_user_id: uuid.UUID, booked: Segment | SegmentDraft
) -> list[Segment]:
    """Active segments with the same type, booking code and departure, whatever
    the provider is called. Includes `booked` itself if it's a saved segment."""
    code = (booked.confirmation_number or "").strip().lower()
    if not code:
        return []
    start = _utc(booked.start_at)
    stmt = (
        select(Segment)
        .where(
            Segment.owner_user_id == owner_user_id,
            Segment.status != "cancelled",
            Segment.type == booked.type,
            func.lower(func.trim(Segment.confirmation_number)) == code,
            Segment.start_at.between(start - timedelta(days=1), start + timedelta(days=1)),
        )
        .order_by(Segment.created_at, Segment.id)
    )
    return [s for s in (await db.execute(stmt)).scalars() if _same_departure(s, booked)]


async def find_replaceable(db: AsyncSession, segment: Segment) -> list[Segment]:
    """Older segments from other emails that `segment` may replace."""
    if segment.status == "cancelled":
        return []
    return [
        s
        for s in await find_same_departures(db, segment.owner_user_id, segment)
        if s.raw_email_id != segment.raw_email_id
        and s.created_at < segment.created_at
        and _same_seats(s.details, segment.details) is not True
    ]


async def check_draft(
    db: AsyncSession, owner_user_id: uuid.UUID, draft: SegmentDraft
) -> DedupVerdict:
    """Is the draft new, already saved, or possibly a newer version of a saved one?"""
    candidates = await find_same_departures(db, owner_user_id, draft)
    same_seats = [_same_seats(s.details, draft.details) for s in candidates]
    if True in same_seats:
        return DedupVerdict("duplicate", candidates[same_seats.index(True)])
    if False in same_seats:
        return DedupVerdict("replacement", candidates[same_seats.index(False)])
    if existing := await find_existing_segment(db, owner_user_id, draft):
        return DedupVerdict("duplicate", existing)
    # Same booking and departure, but nothing to tell the two apart by.
    if candidates:
        return DedupVerdict("replacement", candidates[0])
    return DedupVerdict("fresh")
