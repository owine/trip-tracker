"""Hourly saq cron: delete stored files that no Document row references.

Request handlers never delete files. Document rows also vanish through
``ON DELETE CASCADE`` (trip and user deletes), which the ORM doesn't see, and
storage is content-addressed across users, so a file can gain a new reference
at any moment. Comparing the disk with the committed rows covers every case.

Preview without deleting: ``python -m trip_tracker.documents.sweep --dry-run``.
"""

from __future__ import annotations

import argparse
import asyncio
import logging
import uuid
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncEngine, async_sessionmaker, create_async_engine

import trip_tracker.models  # noqa: F401  # register every mapper for `python -m`
from trip_tracker.config import WorkerSettings
from trip_tracker.documents.helpers import is_pdf, sha256_hex
from trip_tracker.documents.storage import LocalFsStorage, StorageBackend
from trip_tracker.ingest.attachments import extract_attachments
from trip_tracker.models.document import Document
from trip_tracker.models.raw_email import RawEmail

_logger = logging.getLogger(__name__)

# Protects a file whose Document row isn't committed yet. `put` refreshes the
# modification time when it reuses a file, so re-uploads get it too.
GRACE_PERIOD = timedelta(hours=1)

# A run that would delete a larger share of the stored files than this is more
# likely a wrong or half-restored database than real orphans.
MAX_DELETE_SHARE = 0.5


@dataclass(frozen=True, slots=True)
class _Scan:
    files: dict[str, datetime]
    expired: list[str]  # unreferenced and past the grace period: to delete
    recent: list[str]  # unreferenced but still within the grace period
    cutoff: datetime
    refusal: str | None  # why the sweep must not delete anything


async def _scan(ctx: dict[str, Any]) -> _Scan:
    """Find the orphans. Lists the files BEFORE reading the rows, so a file
    whose row commits in between is seen as referenced."""
    storage: StorageBackend = ctx["storage"]
    settings: WorkerSettings = ctx["settings"]
    cutoff = datetime.now(UTC) - GRACE_PERIOD
    files = await storage.list_files()
    async with async_sessionmaker(ctx["engine"])() as db:
        referenced = set((await db.execute(select(Document.storage_key))).scalars())

    orphans = [key for key in files if key not in referenced]
    expired = [key for key in orphans if files[key] < cutoff]
    recent = [key for key in orphans if files[key] >= cutoff]

    refusal = None
    if files and not referenced:
        refusal = (
            f"the documents table is empty but storage has {len(files)} files; "
            "was the database restored?"
        )
    elif len(expired) > MAX_DELETE_SHARE * len(files) and not settings.sweep_allow_mass_delete:
        refusal = (
            f"it would delete {len(expired)} of {len(files)} stored files, over "
            f"{MAX_DELETE_SHARE:.0%}; set SWEEP_ALLOW_MASS_DELETE=1 if that's right"
        )
    return _Scan(files, expired, recent, cutoff, refusal)


async def sweep_orphan_files(ctx: dict[str, Any]) -> None:
    """Delete unreferenced files older than GRACE_PERIOD.

    Checks the modification time again right before each delete, in case an
    upload has just reused the file.
    """
    storage: StorageBackend = ctx["storage"]
    scan = await _scan(ctx)
    if scan.refusal is not None:
        _logger.error("sweep_orphan_files skipped, nothing deleted: %s", scan.refusal)
        return

    deleted = failed = 0
    for key in scan.expired:
        try:
            current = await storage.modified_at(key)
            if current is None or current >= scan.cutoff:
                continue
            await storage.delete(key)
        except Exception:
            failed += 1
            _logger.exception("sweep_orphan_files: delete failed key=%s", key)
        else:
            deleted += 1
    _logger.info("sweep_orphan_files deleted=%d failed=%d", deleted, failed)


async def _find_in_raw_emails(engine: AsyncEngine, keys: set[str]) -> dict[str, uuid.UUID]:
    """Map each key to a stored email that has the same PDF attached.

    A key is the PDF's sha256, but raw_emails doesn't record attachment hashes,
    so hash them here, loading one email at a time.
    """
    found: dict[str, uuid.UUID] = {}
    async with async_sessionmaker(engine)() as db:
        for email_id in (await db.execute(select(RawEmail.id))).scalars().all():
            if len(found) == len(keys):
                break
            blob = await db.scalar(select(RawEmail.mime_blob).where(RawEmail.id == email_id))
            for attachment in extract_attachments(blob or b""):
                if not is_pdf(attachment.payload):
                    continue
                sha = sha256_hex(attachment.payload)
                key = f"{sha[:2]}/{sha}"
                if key in keys:
                    found.setdefault(key, email_id)
    return found


async def dry_run_report(ctx: dict[str, Any]) -> str:
    """Describe what sweep_orphan_files would do now. Deletes nothing."""
    storage: StorageBackend = ctx["storage"]
    scan = await _scan(ctx)
    orphans = [*scan.expired, *scan.recent]
    emails = await _find_in_raw_emails(ctx["engine"], set(orphans)) if orphans else {}

    lines = []
    total = 0
    for key in orphans:
        size = await storage.size(key) or 0
        source = f"in raw email {emails[key]}" if key in emails else "not in any raw email"
        line = f"{key}  {size} bytes  {scan.files[key].isoformat(timespec='seconds')}  {source}"
        if key in scan.recent:
            line += "  (kept for now: within the grace period)"
        else:
            total += size
        lines.append(line)

    recoverable = sum(key in emails for key in scan.expired)
    lines += [
        f"Would delete {len(scan.expired)} of {len(scan.files)} stored files ({total} bytes); "
        f"{recoverable} of them recoverable from raw emails.",
        f"{len(scan.recent)} more within the grace period.",
    ]
    if scan.refusal is not None:
        lines.append(f"The sweep would skip this run and delete nothing: {scan.refusal}")
    return "\n".join(lines)


async def _dry_run() -> None:
    settings = WorkerSettings()
    engine = create_async_engine(settings.database_url)
    try:
        ctx = {
            "engine": engine,
            "settings": settings,
            "storage": LocalFsStorage(settings.documents_dir),
        }
        print(await dry_run_report(ctx))
    finally:
        await engine.dispose()


if __name__ == "__main__":
    parser = argparse.ArgumentParser(
        prog="python -m trip_tracker.documents.sweep",
        description="Preview the orphaned-file sweep. The worker runs the real one hourly.",
    )
    parser.add_argument(
        "--dry-run", action="store_true", required=True, help="list orphans, delete nothing"
    )
    parser.parse_args()
    asyncio.run(_dry_run())
