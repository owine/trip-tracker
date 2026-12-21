"""Document storage Protocol + LocalFsStorage. Spec §5."""

from __future__ import annotations

import os
import re
from collections.abc import AsyncIterator
from datetime import UTC, datetime
from pathlib import Path
from typing import Protocol

_KEY_RE = re.compile(r"^[0-9a-f]{2}/[0-9a-f]{64}$")
_CHUNK = 64 * 1024


def _validate_key(key: str) -> None:
    if not _KEY_RE.fullmatch(key):
        raise ValueError(f"invalid storage_key: {key!r}")


class StorageBackend(Protocol):
    """File storage abstraction. v0.5.0 ships LocalFsStorage; S3 in Phase 5.x.

    NOTE: `open` is `async def` (returning AsyncIterator[bytes]) so future S3
    backends can do an async metadata check before yielding. Call sites use
    `async for chunk in await storage.open(key):` (double-await — the await
    resolves the coroutine, the async-for iterates).
    """

    async def put(self, sha256: str, content: bytes) -> str:
        """Persist content. Returns storage_key. Idempotent on identical content.

        Reusing an existing file refreshes its modification time, which keeps
        the orphan sweep (documents/sweep.py) off it until the row commits.
        """

    async def open(self, storage_key: str) -> AsyncIterator[bytes]:
        """Iterate file content in chunks. Raises ValueError on bad key."""

    async def delete(self, storage_key: str) -> None:
        """Remove file. Idempotent: missing file is not an error.

        Raises ValueError on a malformed key (path-traversal guard).
        """

    async def list_files(self) -> dict[str, datetime]:
        """Every stored key with its modification time (UTC)."""

    async def modified_at(self, storage_key: str) -> datetime | None:
        """Modification time (UTC), or None if the file is missing.

        Raises ValueError on a malformed key.
        """

    async def size(self, storage_key: str) -> int | None:
        """Size in bytes, or None if the file is missing.

        Raises ValueError on a malformed key.
        """

    def absolute_path(self, storage_key: str) -> str | None:
        """Return absolute FS path for X-Accel mode, or None if not local."""


class LocalFsStorage:
    """Filesystem-backed StorageBackend. Content-addressed under <root>/<sha[:2]>/<sha>."""

    def __init__(self, root: Path | str) -> None:
        self._root = Path(root)
        self._root.mkdir(parents=True, exist_ok=True)

    async def put(self, sha256: str, content: bytes) -> str:
        if not re.fullmatch(r"[0-9a-f]{64}", sha256):
            raise ValueError(f"invalid sha256: {sha256!r}")
        key = f"{sha256[:2]}/{sha256}"
        target = self._root / key
        try:
            os.utime(target)
        except FileNotFoundError:
            pass  # new content: write it below
        else:
            return key
        target.parent.mkdir(parents=True, exist_ok=True)
        tmp = target.with_suffix(".tmp")
        tmp.write_bytes(content)
        os.replace(tmp, target)
        return key

    async def open(self, storage_key: str) -> AsyncIterator[bytes]:
        _validate_key(storage_key)
        path = self._root / storage_key

        async def _iter() -> AsyncIterator[bytes]:
            with path.open("rb") as fh:
                while chunk := fh.read(_CHUNK):
                    yield chunk

        return _iter()

    async def delete(self, storage_key: str) -> None:
        _validate_key(storage_key)
        path = self._root / storage_key
        try:
            path.unlink()
        except FileNotFoundError:
            return  # idempotent

    async def list_files(self) -> dict[str, datetime]:
        files: dict[str, datetime] = {}
        for path in self._root.glob("*/*"):
            key = path.relative_to(self._root).as_posix()
            if not _KEY_RE.fullmatch(key):
                continue  # e.g. the .tmp of a put in progress
            modified = await self.modified_at(key)
            if modified is not None:
                files[key] = modified
        return files

    async def modified_at(self, storage_key: str) -> datetime | None:
        _validate_key(storage_key)
        try:
            mtime = (self._root / storage_key).stat().st_mtime
        except FileNotFoundError:
            return None
        return datetime.fromtimestamp(mtime, UTC)

    async def size(self, storage_key: str) -> int | None:
        _validate_key(storage_key)
        try:
            return (self._root / storage_key).stat().st_size
        except FileNotFoundError:
            return None

    def absolute_path(self, storage_key: str) -> str:
        _validate_key(storage_key)
        return str(self._root / storage_key)
