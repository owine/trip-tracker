"""Document delete → storage cleanup (documents/events.py)."""

from __future__ import annotations

import asyncio
import hashlib
import logging
import subprocess
import sys
from contextlib import asynccontextmanager
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock

import httpx
import pytest
from sqlalchemy.ext.asyncio import AsyncSession

from trip_tracker.app import create_app
from trip_tracker.auth.session import SessionPayload, encode_session
from trip_tracker.config import Settings
from trip_tracker.documents import events
from trip_tracker.documents.storage import LocalFsStorage
from trip_tracker.models.document import Document
from trip_tracker.models.user import User

_PDF = b"%PDF-1.4\n%test document\n%%EOF\n"


def _cookie(user, settings):
    return {
        "tt_session": encode_session(
            SessionPayload(user_id=user.id, oidc_subject=user.oidc_subject),
            secret=settings.session_secret.get_secret_value(),
            max_age=3600,
        )
    }


@asynccontextmanager
async def _ctx(app, settings, user):
    transport = httpx.ASGITransport(app=app)
    async with (
        app.router.lifespan_context(app),
        httpx.AsyncClient(
            transport=transport,
            base_url="http://test",
            cookies=_cookie(user, settings),
        ) as client,
    ):
        yield client


@pytest.fixture
def authenticated_client_factory(db_url, monkeypatch):
    monkeypatch.setenv("DATABASE_URL", db_url)

    def _make(user):
        settings = Settings()
        app = create_app(settings=settings)
        return _ctx(app, settings, user)

    return _make


async def _settle() -> None:
    """Let any cleanup task scheduled by the listener run to completion."""
    for _ in range(20):
        await asyncio.sleep(0.005)


def _exists(path: Path) -> bool:
    return path.exists()


async def _user(db: AsyncSession, sub: str) -> User:
    u = User(oidc_subject=sub, email=f"{sub}@x.com", display_name=sub)
    db.add(u)
    await db.flush()
    return u


async def _stored_doc(db: AsyncSession, owner: User, storage: LocalFsStorage) -> Document:
    sha = hashlib.sha256(_PDF).hexdigest()
    key = await storage.put(sha, _PDF)
    d = Document(
        owner_user_id=owner.id,
        filename="itinerary.pdf",
        mime_type="application/pdf",
        size_bytes=len(_PDF),
        sha256=sha,
        storage_key=key,
    )
    db.add(d)
    await db.commit()
    return d


@pytest.mark.asyncio
async def test_delete_route_removes_file_from_storage(
    db_session, authenticated_client_factory
) -> None:
    storage = LocalFsStorage(Settings().documents_dir)
    u = await _user(db_session, "ev1")
    d = await _stored_doc(db_session, u, storage)
    path = Path(storage.absolute_path(d.storage_key))
    assert _exists(path)

    async with authenticated_client_factory(u) as client:
        r = await client.delete(f"/documents/{d.id}")
        await _settle()

    assert r.status_code == 204
    assert not _exists(path)


@pytest.mark.asyncio
async def test_delete_route_keeps_file_shared_with_another_users_document(
    db_session, authenticated_client_factory
) -> None:
    """Storage is content-addressed across users: the same PDF forwarded by two
    travelers is one file under two Document rows. Deleting one row must not
    take the other user's file with it."""
    storage = LocalFsStorage(Settings().documents_dir)
    alice = await _user(db_session, "ev-alice")
    bob = await _user(db_session, "ev-bob")
    alice_doc = await _stored_doc(db_session, alice, storage)
    bob_doc = await _stored_doc(db_session, bob, storage)
    assert alice_doc.storage_key == bob_doc.storage_key
    path = Path(storage.absolute_path(bob_doc.storage_key))

    async with authenticated_client_factory(alice) as client:
        r = await client.delete(f"/documents/{alice_doc.id}")
        await _settle()

    assert r.status_code == 204
    assert _exists(path)


@pytest.mark.parametrize("module", ["trip_tracker.app", "trip_tracker.worker"])
def test_entrypoint_import_registers_listener(module: str) -> None:
    """In-process tests import events.py themselves, which masks a missing
    import in production; a fresh interpreter shows what the entrypoint loads."""
    code = (
        f"import sys, {module}; "
        "sys.exit(0 if 'trip_tracker.documents.events' in sys.modules else 1)"
    )
    result = subprocess.run([sys.executable, "-c", code], check=False, capture_output=True)
    assert result.returncode == 0, result.stderr.decode()


@pytest.mark.asyncio
async def test_worker_startup_sets_storage_for_events(
    db_url: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("DATABASE_URL", db_url)
    monkeypatch.setattr(events, "_storage", None)
    from trip_tracker.worker import shutdown, startup

    ctx: dict = {}
    await startup(ctx)
    try:
        assert events._storage is ctx["storage"]
    finally:
        await shutdown(ctx)


def test_after_delete_without_storage_logs_warning(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    monkeypatch.setattr(events, "_storage", None)
    target = MagicMock(id="doc-1", storage_key="ab/" + "a" * 64)

    with caplog.at_level(logging.WARNING, logger=events.__name__):
        events._document_after_delete(MagicMock(), MagicMock(), target)

    assert "storage not set" in caplog.text
    assert target.storage_key in caplog.text


@pytest.mark.asyncio
async def test_safe_delete_logs_storage_exception(caplog: pytest.LogCaptureFixture) -> None:
    storage = MagicMock()
    storage.delete = AsyncMock(side_effect=OSError("disk on fire"))

    with caplog.at_level(logging.ERROR, logger=events.__name__):
        await events._safe_delete(storage, "ab/" + "a" * 64)  # must not raise

    assert "storage.delete failed" in caplog.text
    assert "disk on fire" in caplog.text


@pytest.mark.asyncio
async def test_safe_delete_calls_storage_delete() -> None:
    storage = MagicMock()
    storage.delete = AsyncMock()

    await events._safe_delete(storage, "ab/" + "a" * 64)

    storage.delete.assert_awaited_once_with("ab/" + "a" * 64)
