"""SQLAlchemy ORM event listeners for documents.

Disk cleanup on Document delete. Registered at import time. The Storage
backend is set via `set_storage_for_events(storage)` from app/worker
startup so this module stays import-free of heavy deps.
"""

from __future__ import annotations

import asyncio
import logging
from typing import TYPE_CHECKING, Any

from sqlalchemy import Connection, event, select

from trip_tracker.models.document import Document

if TYPE_CHECKING:
    from trip_tracker.documents.storage import StorageBackend

_logger = logging.getLogger(__name__)
_storage: StorageBackend | None = None
_pending: set[asyncio.Task[None]] = set()


def set_storage_for_events(storage: StorageBackend) -> None:
    """Inject the storage backend used by the after_delete listener."""
    global _storage
    _storage = storage


@event.listens_for(Document, "after_delete")
def _document_after_delete(_mapper: Any, connection: Connection, target: Document) -> None:
    """Schedule disk cleanup after the row is deleted.

    Storage is content-addressed across users (``<sha[:2]>/<sha>``), and only
    ``(owner_user_id, sha256)`` is unique, so another Document may share this
    file. ``connection`` is the flush's own connection, where this row is
    already gone: any row still found references the file, so keep it.
    """
    if _storage is None:
        _logger.warning(
            "Document %s deleted but storage not set; orphan file at %s",
            target.id,
            target.storage_key,
        )
        return
    key = target.storage_key
    still_referenced = connection.execute(
        select(Document.id).where(Document.storage_key == key).limit(1)
    ).first()
    if still_referenced is not None:
        return
    task = asyncio.create_task(_safe_delete(_storage, key))
    # The event loop holds tasks only weakly: keep a strong reference until done.
    _pending.add(task)
    task.add_done_callback(_pending.discard)


async def _safe_delete(storage: StorageBackend, key: str) -> None:
    try:
        await storage.delete(key)
    except Exception:
        _logger.exception("storage.delete failed for key=%s", key)
