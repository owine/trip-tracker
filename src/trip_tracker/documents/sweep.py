"""Hourly saq cron: delete stored files that no Document row references.

Request handlers never delete files. Document rows also vanish through
``ON DELETE CASCADE`` (trip and user deletes), which the ORM doesn't see, and
storage is content-addressed across users, so a file can gain a new reference
at any moment. Comparing the disk with the committed rows covers every case.
"""

from __future__ import annotations

import logging
from datetime import UTC, datetime, timedelta
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import async_sessionmaker

from trip_tracker.documents.storage import StorageBackend
from trip_tracker.models.document import Document

_logger = logging.getLogger(__name__)

# Protects a file whose Document row isn't committed yet. `put` refreshes the
# modification time when it reuses a file, so re-uploads get it too.
GRACE_PERIOD = timedelta(hours=1)


async def sweep_orphan_files(ctx: dict[str, Any]) -> None:
    """Delete unreferenced files older than GRACE_PERIOD.

    The order matters: list the files BEFORE reading the rows, so a file whose
    row commits in between is seen as referenced, and check the modification
    time again right before each delete, in case an upload has just reused it.
    """
    storage: StorageBackend = ctx["storage"]
    cutoff = datetime.now(UTC) - GRACE_PERIOD
    files = await storage.list_files()
    async with async_sessionmaker(ctx["engine"])() as db:
        referenced = set((await db.execute(select(Document.storage_key))).scalars())

    deleted = failed = 0
    for key, modified in files.items():
        if key in referenced or modified >= cutoff:
            continue
        try:
            current = await storage.modified_at(key)
            if current is None or current >= cutoff:
                continue
            await storage.delete(key)
        except Exception:
            failed += 1
            _logger.exception("sweep_orphan_files: delete failed key=%s", key)
        else:
            deleted += 1
    _logger.info("sweep_orphan_files deleted=%d failed=%d", deleted, failed)
