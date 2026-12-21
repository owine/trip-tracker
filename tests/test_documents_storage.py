"""LocalFsStorage round-trips, path-traversal guard, idempotency."""

from __future__ import annotations

import os
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from trip_tracker.documents.storage import LocalFsStorage, StorageBackend

GOOD_KEY = "ab/" + "a" * 64
BAD_KEYS = [
    "../etc/passwd",
    "ab/../../../tmp/x",
    "AB/" + "a" * 64,  # non-lower hex prefix
    "ab/" + "a" * 63,  # short
    "ab/" + "a" * 65,  # long
    "ab/" + "g" * 64,  # non-hex
    "abc/" + "a" * 64,  # 3-char prefix
    "/absolute",
]


@pytest.fixture
def storage(tmp_path: Path) -> LocalFsStorage:
    return LocalFsStorage(tmp_path)


@pytest.mark.asyncio
async def test_put_then_open_round_trips(storage: LocalFsStorage) -> None:
    sha = "a" * 64
    key = await storage.put(sha, b"hello world")
    assert key == f"{sha[:2]}/{sha}"
    chunks = []
    async for chunk in await storage.open(key):
        chunks.append(chunk)
    assert b"".join(chunks) == b"hello world"


@pytest.mark.asyncio
async def test_put_is_idempotent_for_existing_key(storage: LocalFsStorage) -> None:
    sha = "b" * 64
    k1 = await storage.put(sha, b"v1")
    k2 = await storage.put(sha, b"v1")
    assert k1 == k2
    chunks = []
    async for chunk in await storage.open(k1):
        chunks.append(chunk)
    assert b"".join(chunks) == b"v1"


@pytest.mark.asyncio
async def test_delete_is_idempotent(storage: LocalFsStorage) -> None:
    sha = "c" * 64
    key = await storage.put(sha, b"x")
    await storage.delete(key)
    await storage.delete(key)  # missing — must not raise


@pytest.mark.asyncio
@pytest.mark.parametrize("bad", BAD_KEYS)
async def test_open_rejects_path_traversal(storage: LocalFsStorage, bad: str) -> None:
    with pytest.raises(ValueError):
        await storage.open(bad)  # ValueError raises during the await, before iteration


@pytest.mark.asyncio
@pytest.mark.parametrize("bad", BAD_KEYS)
async def test_delete_rejects_path_traversal(storage: LocalFsStorage, bad: str) -> None:
    with pytest.raises(ValueError):
        await storage.delete(bad)


@pytest.mark.parametrize("bad", BAD_KEYS)
def test_absolute_path_rejects_path_traversal(storage: LocalFsStorage, bad: str) -> None:
    with pytest.raises(ValueError):
        storage.absolute_path(bad)


def test_absolute_path_returns_full_path_for_good_key(
    storage: LocalFsStorage, tmp_path: Path
) -> None:
    assert storage.absolute_path(GOOD_KEY) == str(tmp_path / GOOD_KEY)


def test_protocol_satisfied(storage: LocalFsStorage) -> None:
    """Static check: LocalFsStorage matches StorageBackend Protocol."""
    sb: StorageBackend = storage  # would mypy-fail if shape mismatches
    assert sb is storage


@pytest.mark.asyncio
async def test_put_refreshes_modification_time_of_existing_file(storage: LocalFsStorage) -> None:
    key = await storage.put("a" * 64, b"x")
    os.utime(storage.absolute_path(key), (0, 0))
    before = datetime.now(UTC) - timedelta(seconds=2)

    await storage.put("a" * 64, b"x")

    modified = await storage.modified_at(key)
    assert modified is not None
    assert modified >= before


@pytest.mark.asyncio
async def test_list_files_reports_stored_keys_only(storage: LocalFsStorage, tmp_path: Path) -> None:
    key = await storage.put("a" * 64, b"x")
    os.utime(storage.absolute_path(key), (0, 0))
    (tmp_path / "stray.txt").write_text("not ours")
    (tmp_path / "aa" / ("b" * 64 + ".tmp")).write_text("half-written put")

    assert await storage.list_files() == {key: datetime.fromtimestamp(0, UTC)}


@pytest.mark.asyncio
async def test_modified_at_is_none_for_missing_file(storage: LocalFsStorage) -> None:
    assert await storage.modified_at(GOOD_KEY) is None


@pytest.mark.asyncio
@pytest.mark.parametrize("bad", BAD_KEYS)
async def test_modified_at_rejects_path_traversal(storage: LocalFsStorage, bad: str) -> None:
    with pytest.raises(ValueError):
        await storage.modified_at(bad)


@pytest.mark.asyncio
async def test_list_files_skips_a_file_that_vanishes_mid_listing(
    storage: LocalFsStorage, tmp_path: Path
) -> None:
    """A dangling symlink is listed by glob but fails stat, like a file deleted in between."""
    link = tmp_path / GOOD_KEY
    link.parent.mkdir()
    link.symlink_to(tmp_path / "gone")

    assert await storage.list_files() == {}


@pytest.mark.asyncio
async def test_size_reports_bytes_or_none(storage: LocalFsStorage) -> None:
    key = await storage.put("a" * 64, b"12345")
    assert await storage.size(key) == 5
    assert await storage.size(GOOD_KEY) is None


@pytest.mark.asyncio
@pytest.mark.parametrize("bad", BAD_KEYS)
async def test_size_rejects_path_traversal(storage: LocalFsStorage, bad: str) -> None:
    with pytest.raises(ValueError):
        await storage.size(bad)
