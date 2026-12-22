"""Save the PDFs that ingest missed in emails that are already parsed.

    python -m trip_tracker.documents.backfill [--dry-run]

Doesn't parse the emails again: no LLM calls, and no changes to parse_status,
segments, trips or expenses. Safe to run again, for example after a failure.
Note that it also restores a document the user has deleted if the email it
came from is still stored.
"""

from __future__ import annotations

import argparse
import asyncio
import uuid
from dataclasses import dataclass, field

from saq import Queue
from sqlalchemy import select
from sqlalchemy.ext.asyncio import (
    AsyncEngine,
    AsyncSession,
    async_sessionmaker,
    create_async_engine,
)

import trip_tracker.models  # noqa: F401  # register every mapper for `python -m`
from trip_tracker.config import WorkerSettings
from trip_tracker.documents.autolink import match_attachment_to_segment, only_trip
from trip_tracker.documents.helpers import is_pdf, sha256_hex
from trip_tracker.documents.persist import upsert_document
from trip_tracker.documents.storage import LocalFsStorage, StorageBackend
from trip_tracker.ingest.aliases import find_alias
from trip_tracker.ingest.attachments import extract_attachments
from trip_tracker.models.document import Document
from trip_tracker.models.raw_email import RawEmail
from trip_tracker.models.segment import Segment
from trip_tracker.search.sync import enqueue_meili_sync


@dataclass(slots=True)
class _Result:
    lines: list[str] = field(default_factory=list)
    emails: int = 0
    skipped: int = 0
    saved: int = 0
    linked: int = 0
    attached: int = 0
    # Per document, the email and trip to fall back to if no email matches a segment.
    fallbacks: dict[uuid.UUID, tuple[uuid.UUID, uuid.UUID]] = field(default_factory=dict)
    to_extract: set[uuid.UUID] = field(default_factory=set)
    to_index: set[uuid.UUID] = field(default_factory=set)


def _build_queue(settings: WorkerSettings) -> Queue:
    """Factory for the saq Queue. Indirected so tests can monkeypatch it."""
    return Queue.from_url(settings.redis_url)


async def _backfill_email(
    db: AsyncSession, storage: StorageBackend | None, email_id: uuid.UUID, result: _Result
) -> None:
    """Save and link one email's PDFs. Doesn't commit. Writes no files without a storage."""
    row = (
        await db.execute(
            select(RawEmail.to_address, RawEmail.mime_blob).where(RawEmail.id == email_id)
        )
    ).one_or_none()
    if row is None:
        return  # deleted since the run started
    result.emails += 1
    alias = await find_alias(db, row.to_address)
    if alias is None:
        result.skipped += 1
        result.lines.append(
            f"raw email {email_id}: skipped, no forwarding alias for {row.to_address}"
        )
        return

    # The alias may have moved to another user since the email was parsed.
    segments = (
        (
            await db.execute(
                select(Segment)
                .where(Segment.raw_email_id == email_id, Segment.owner_user_id == alias.user_id)
                .order_by(Segment.start_at, Segment.id)
            )
        )
        .scalars()
        .all()
    )
    trip_id = only_trip(segments)
    for att in extract_attachments(row.mime_blob):
        if not is_pdf(att.payload):
            continue
        sha = sha256_hex(att.payload)
        doc = (
            await db.execute(
                select(Document).where(
                    Document.owner_user_id == alias.user_id, Document.sha256 == sha
                )
            )
        ).scalar_one_or_none()
        # Upsert only a missing row: on an existing one it would change which
        # email the document points at, back and forth on every run.
        inserted = False
        if doc is None:
            doc_id, inserted = await upsert_document(
                db, att, sha, raw_email_id=email_id, owner_user_id=alias.user_id
            )
            if inserted and storage is not None:
                await storage.put(sha, att.payload)
            doc = await db.get_one(Document, doc_id)
        result.saved += inserted

        # Another email with the same PDF may have saved it without having the
        # segment. A document with a trip was linked, unlinked or uploaded by
        # hand, so leave that one alone.
        if doc.segment_id is None and doc.trip_id is None:
            segment_id = match_attachment_to_segment(att.filename, segments)
            if segment_id is None:
                link = "no matching segment"
                if trip_id is not None:
                    result.fallbacks.setdefault(doc.id, (email_id, trip_id))
            else:
                doc.segment_id = segment_id
                doc.trip_id = next(s.trip_id for s in segments if s.id == segment_id)
                doc.raw_email_id = email_id
                result.linked += 1
                link = f"linked to segment {segment_id}"
                if doc.extract_status != "pending":
                    result.to_index.add(doc.id)
        else:
            link = "link unchanged"
        # Includes documents whose extraction was never enqueued. The task
        # skips one that's already done.
        if doc.extract_status == "pending":
            result.to_extract.add(doc.id)
        state = "new" if inserted else "already saved"
        result.lines.append(
            f"raw email {email_id}: {att.filename}  {len(att.payload)} bytes  {state}, {link}"
        )


async def _attach_to_trips(db: AsyncSession, result: _Result) -> None:
    """Attach the documents that no email matched to a segment to their email's trip.

    Runs after all the emails, because a document with a trip isn't linked
    again: an early fallback would block a later email's better match.
    """
    for doc_id, (email_id, trip_id) in result.fallbacks.items():
        doc = await db.get_one(Document, doc_id)
        if doc.segment_id is not None or doc.trip_id is not None:
            continue
        doc.trip_id = trip_id
        doc.raw_email_id = email_id
        result.attached += 1
        if doc.extract_status != "pending":
            result.to_index.add(doc.id)
        result.lines.append(
            f"raw email {email_id}: {doc.filename}  attached to trip {trip_id}, "
            "the only one its segments are on"
        )


async def backfill_documents(
    engine: AsyncEngine, settings: WorkerSettings, *, dry_run: bool
) -> str:
    """Run the backfill and return a report.

    A dry run makes the same database changes but never commits them, so its
    report also covers a PDF that several emails share.
    """
    storage = None if dry_run else LocalFsStorage(settings.documents_dir)
    result = _Result()
    async with async_sessionmaker(engine)() as db:
        email_ids = (
            (
                await db.execute(
                    select(RawEmail.id)
                    .where(RawEmail.parse_status != "pending")
                    .order_by(RawEmail.received_at, RawEmail.id)
                )
            )
            .scalars()
            .all()
        )
        for email_id in email_ids:
            await _backfill_email(db, storage, email_id, result)
            if not dry_run:
                await db.commit()
        await _attach_to_trips(db, result)
        if not dry_run:
            await db.commit()

    # Only now, so that extraction indexes each document with its final link.
    if not dry_run:
        await _enqueue(settings, result)

    result.lines.append(
        f"{'Would save' if dry_run else 'Saved'} {result.saved} new documents and "
        f"{'link' if dry_run else 'linked'} {result.linked} to segments, "
        f"{result.attached} attached to a trip only, "
        f"from {result.emails} parsed emails; {result.skipped} emails skipped."
    )
    return "\n".join(result.lines)


async def _enqueue(settings: WorkerSettings, result: _Result) -> None:
    """A failure here propagates: the documents are saved, and running the
    command again enqueues them."""
    queue = _build_queue(settings)
    try:
        for doc_id in result.to_extract:
            await queue.enqueue("extract_document", document_id=str(doc_id))
    finally:
        await queue.disconnect()
    for doc_id in result.to_index:
        await enqueue_meili_sync(settings, entity="document", entity_id=doc_id)


async def _run(*, dry_run: bool) -> None:
    settings = WorkerSettings()
    engine = create_async_engine(settings.database_url)
    try:
        print(await backfill_documents(engine, settings, dry_run=dry_run))
    finally:
        await engine.dispose()


if __name__ == "__main__":
    parser = argparse.ArgumentParser(
        prog="python -m trip_tracker.documents.backfill",
        description="Save PDFs that were missed in emails that are already parsed.",
    )
    parser.add_argument(
        "--dry-run", action="store_true", help="report what would be saved, change nothing"
    )
    asyncio.run(_run(dry_run=parser.parse_args().dry_run))
