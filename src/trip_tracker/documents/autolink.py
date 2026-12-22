"""Filename → segment.id auto-link heuristic. Spec §7."""

from __future__ import annotations

import re
import uuid
from collections.abc import Sequence
from datetime import date
from typing import TYPE_CHECKING, cast

from sqlalchemy import select

if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncSession

    from trip_tracker.models.segment import Segment

_DATE_DASH = re.compile(r"(\d{4})-(\d{2})-(\d{2})")
_DATE_COMPACT = re.compile(r"(\d{4})(\d{2})(\d{2})")


def _first_date(filename: str) -> date | None:
    """The first real date in the filename. Ticket numbers match the patterns too."""
    for pattern in (_DATE_DASH, _DATE_COMPACT):
        for m in pattern.finditer(filename):
            try:
                return date(int(m.group(1)), int(m.group(2)), int(m.group(3)))
            except ValueError:
                continue
    return None


def match_attachment_to_segment(
    filename: str,
    segments: Sequence[object],
) -> uuid.UUID | None:
    """Return the matching segment.id or None.

    Three rules, first match wins:
      1. confirmation_number (exact, case-insensitive, as whole word)
      2. flight_number / train_number (same shape, from Segment.details)
      3. unique start_at::date (YYYY-MM-DD or YYYYMMDD in filename)

    Ambiguous date matches (≥2 segments on the same day) → None.

    `segments` is typed as Sequence[object] to keep the function purely
    structural — callers pass real Segment ORM rows or dataclass test fakes.
    """
    # Rule 1: confirmation number
    for s in segments:
        conf = getattr(s, "confirmation_number", None)
        if conf:
            # Match as whole alphanumeric token (not surrounded by letters/digits)
            pattern = rf"(?<![a-zA-Z0-9]){re.escape(conf)}(?![a-zA-Z0-9])"
            if re.search(pattern, filename, re.IGNORECASE):
                return cast(uuid.UUID, getattr(s, "id"))  # noqa: B009

    # Rule 2: vehicle number (flight_number or train_number from details)
    for s in segments:
        details = getattr(s, "details", None) or {}
        for key in ("flight_number", "train_number"):
            vnum = details.get(key)
            if vnum:
                pattern = rf"(?<![a-zA-Z0-9]){re.escape(str(vnum))}(?![a-zA-Z0-9])"
                if re.search(pattern, filename, re.IGNORECASE):
                    return cast(uuid.UUID, getattr(s, "id"))  # noqa: B009

    # Rule 3: unique date
    target = _first_date(filename)
    if target is None:
        return None

    same_day = [
        s
        for s in segments
        if getattr(s, "start_at", None) and getattr(s, "start_at").date() == target  # noqa: B009
    ]
    if len(same_day) == 1:
        return cast(uuid.UUID, getattr(same_day[0], "id"))  # noqa: B009
    return None


def only_trip(segments: Sequence[Segment]) -> uuid.UUID | None:
    """The trip all the segments are on, or None if there isn't exactly one."""
    trip_ids = {s.trip_id for s in segments}
    return trip_ids.pop() if len(trip_ids) == 1 else None


async def autolink_pending_for_email(
    db: AsyncSession,
    *,
    raw_email_id: uuid.UUID,
) -> list[uuid.UUID]:
    """For each Document with raw_email_id=:rid AND segment_id IS NULL,
    look up that email's segments and run match_attachment_to_segment.
    Update the doc with segment_id + trip_id when matched. Without a match, a
    doc that has no trip gets the one trip all the segments are on, if any, so
    that it shows up on a trip page. A later email can still match a segment.

    Returns the changed docs whose search entry is now out of date. Extraction
    indexes the ones still pending.

    Manual links (set via /documents/{id}/link) are preserved by the
    `segment_id IS NULL` filter — the heuristic skips already-linked docs.
    """
    # Local imports to avoid circulars at module-import time.
    from trip_tracker.models.document import Document
    from trip_tracker.models.segment import Segment

    docs = (
        (
            await db.execute(
                select(Document).where(
                    Document.raw_email_id == raw_email_id,
                    Document.segment_id.is_(None),
                )
            )
        )
        .scalars()
        .all()
    )
    if not docs:
        return []

    segs = (
        (await db.execute(select(Segment).where(Segment.raw_email_id == raw_email_id)))
        .scalars()
        .all()
    )
    if not segs:
        return []

    trip_id = only_trip(segs)
    to_index: list[uuid.UUID] = []
    for doc in docs:
        match_id = match_attachment_to_segment(doc.filename, segs)
        if match_id is not None:
            doc.segment_id = match_id
            doc.trip_id = next(s.trip_id for s in segs if s.id == match_id)
        elif doc.trip_id is None and trip_id is not None:
            doc.trip_id = trip_id
        else:
            continue
        if doc.extract_status != "pending":
            to_index.append(doc.id)
    await db.commit()
    return to_index
