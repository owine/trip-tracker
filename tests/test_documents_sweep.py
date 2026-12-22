"""Orphan sweep: stored files no committed Document row references (documents/sweep.py)."""

from __future__ import annotations

import hashlib
import logging
import os
import subprocess
import sys
import time
from collections.abc import AsyncIterator
from datetime import UTC, date, datetime, timedelta
from email.message import EmailMessage
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock

import pytest
import pytest_asyncio
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine

from tests.forwarded_mail import apple_mail_forward
from trip_tracker.config import Settings
from trip_tracker.documents import sweep
from trip_tracker.documents.storage import LocalFsStorage
from trip_tracker.documents.sweep import sweep_orphan_files
from trip_tracker.models.document import Document
from trip_tracker.models.raw_email import RawEmail
from trip_tracker.models.trip import Trip
from trip_tracker.models.trip_traveler import TripTraveler
from trip_tracker.models.user import User

_PDF = b"%PDF-1.4\n%test document\n%%EOF\n"
_PAST_GRACE = timedelta(hours=2)


@pytest.fixture
def storage() -> LocalFsStorage:
    """The directory the app under test uses, too."""
    return LocalFsStorage(Settings().documents_dir)


@pytest_asyncio.fixture
async def ctx(db_url: str, storage: LocalFsStorage) -> AsyncIterator[dict[str, Any]]:
    engine = create_async_engine(db_url)
    yield {"engine": engine, "storage": storage, "settings": Settings()}
    await engine.dispose()


def _path(storage: LocalFsStorage, key: str) -> Path:
    return Path(storage.absolute_path(key))


def _exists(storage: LocalFsStorage, key: str) -> bool:
    return _path(storage, key).exists()


def _age(storage: LocalFsStorage, key: str, by: timedelta) -> None:
    stamp = time.time() - by.total_seconds()
    os.utime(_path(storage, key), (stamp, stamp))


async def _put(storage: LocalFsStorage, content: bytes = _PDF) -> str:
    return await storage.put(hashlib.sha256(content).hexdigest(), content)


async def _user(db: AsyncSession, sub: str) -> User:
    u = User(oidc_subject=sub, email=f"{sub}@x.com", display_name=sub)
    db.add(u)
    await db.flush()
    return u


async def _trip(db: AsyncSession, owner: User, **kw: Any) -> Trip:
    t = Trip(
        title="T",
        start_date=date(2026, 1, 1),
        end_date=date(2026, 1, 2),
        created_by=owner.id,
        **kw,
    )
    db.add(t)
    await db.flush()
    db.add(TripTraveler(trip_id=t.id, user_id=owner.id, role="owner"))
    await db.flush()
    return t


def _doc(owner: User, key: str, trip: Trip | None = None) -> Document:
    return Document(
        owner_user_id=owner.id,
        trip_id=trip.id if trip else None,
        filename="itinerary.pdf",
        mime_type="application/pdf",
        size_bytes=len(_PDF),
        sha256=key.split("/")[1],
        storage_key=key,
    )


async def _add_referenced(db: AsyncSession, storage: LocalFsStorage, count: int = 1) -> list[str]:
    """Old files that rows still reference, so the mass-deletion guard lets the
    sweep run and it's the rule under test that decides."""
    owner = await _user(db, "sw-bystander")
    keys = [await _put(storage, f"referenced {i}".encode()) for i in range(count)]
    for key in keys:
        _age(storage, key, _PAST_GRACE)
    db.add_all([_doc(owner, key) for key in keys])
    await db.commit()
    return keys


async def _doc_count(db: AsyncSession) -> int:
    return (await db.execute(select(func.count()).select_from(Document))).scalar_one()


@pytest.mark.asyncio
async def test_deleted_documents_file_is_swept(
    db_session, authenticated_client_factory, ctx, storage
) -> None:
    await _add_referenced(db_session, storage)
    u = await _user(db_session, "sw-doc")
    key = await _put(storage)
    d = _doc(u, key)
    db_session.add(d)
    await db_session.commit()

    async with authenticated_client_factory(u) as client:
        r = await client.delete(f"/documents/{d.id}")
    assert r.status_code == 204
    assert _exists(storage, key), "the request itself must not touch the file"

    _age(storage, key, _PAST_GRACE)
    await sweep_orphan_files(ctx)
    assert not _exists(storage, key)


@pytest.mark.asyncio
async def test_deleted_trips_files_are_swept(
    db_session, authenticated_client_factory, ctx, storage
) -> None:
    """The rows go through ON DELETE CASCADE, which the ORM never sees."""
    await _add_referenced(db_session, storage)
    u = await _user(db_session, "sw-trip")
    t = await _trip(db_session, u)
    key = await _put(storage)
    db_session.add(_doc(u, key, t))
    await db_session.commit()

    async with authenticated_client_factory(u) as client:
        r = await client.post(f"/trips/{t.id}/delete")
    assert r.status_code == 303
    assert await _doc_count(db_session) == 1, "only the bystander's"

    _age(storage, key, _PAST_GRACE)
    await sweep_orphan_files(ctx)
    assert not _exists(storage, key)


@pytest.mark.asyncio
async def test_purged_merged_trips_files_are_swept(db_session, ctx, storage) -> None:
    from trip_tracker.worker import purge_merged_trips

    await _add_referenced(db_session, storage)
    u = await _user(db_session, "sw-purge")
    target = await _trip(db_session, u)
    merged = await _trip(
        db_session, u, merged_into_id=target.id, merged_at=datetime.now(UTC) - timedelta(days=8)
    )
    key = await _put(storage)
    db_session.add(_doc(u, key, merged))
    await db_session.commit()

    await purge_merged_trips(ctx)
    assert await _doc_count(db_session) == 1, "only the bystander's"

    _age(storage, key, _PAST_GRACE)
    await sweep_orphan_files(ctx)
    assert not _exists(storage, key)


@pytest.mark.asyncio
async def test_file_shared_with_another_users_document_is_kept(
    db_session, authenticated_client_factory, ctx, storage
) -> None:
    """Storage is content-addressed across users: the same PDF forwarded by two
    travelers is one file under two Document rows."""
    alice, bob = await _user(db_session, "sw-alice"), await _user(db_session, "sw-bob")
    key = await _put(storage)
    alice_doc = _doc(alice, key)
    db_session.add_all([alice_doc, _doc(bob, key)])
    await db_session.commit()

    async with authenticated_client_factory(alice) as client:
        r = await client.delete(f"/documents/{alice_doc.id}")
    assert r.status_code == 204

    _age(storage, key, _PAST_GRACE)
    await sweep_orphan_files(ctx)
    assert _exists(storage, key)


@pytest.mark.asyncio
async def test_reuploaded_shared_file_survives_until_its_row_commits(
    db_session, ctx, storage
) -> None:
    """An uncommitted row is invisible to the sweep, so the refreshed
    modification time is what protects the file."""
    await _add_referenced(db_session, storage)
    bob = await _user(db_session, "sw-reup")
    await db_session.commit()
    key = await _put(storage)
    _age(storage, key, _PAST_GRACE)

    db_session.add(_doc(bob, key))
    await db_session.flush()
    await _put(storage)
    await sweep_orphan_files(ctx)
    await db_session.commit()

    assert _exists(storage, key)


@pytest.mark.asyncio
async def test_file_reused_while_the_sweep_runs_is_kept(
    db_session, ctx, storage, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The modification time is checked again right before the delete, not only
    in the listing taken at the start."""
    await _add_referenced(db_session, storage)
    key = await _put(storage)
    _age(storage, key, _PAST_GRACE)
    list_files = storage.list_files

    async def _list_then_reupload() -> dict[str, datetime]:
        listing = await list_files()
        await _put(storage)
        return listing

    monkeypatch.setattr(storage, "list_files", _list_then_reupload)
    await sweep_orphan_files(ctx)
    assert _exists(storage, key)


@pytest.mark.asyncio
async def test_orphan_within_grace_period_is_kept(db_session, ctx, storage) -> None:
    await _add_referenced(db_session, storage)
    key = await _put(storage)
    _age(storage, key, timedelta(minutes=55))
    await sweep_orphan_files(ctx)
    assert _exists(storage, key)


@pytest.mark.asyncio
async def test_failed_delete_is_logged_and_the_sweep_continues(
    db_session, ctx, storage, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    await _add_referenced(db_session, storage, 3)
    keys = [await _put(storage, c) for c in (b"a", b"b", b"c")]
    for key in keys:
        _age(storage, key, _PAST_GRACE)
    delete = storage.delete
    monkeypatch.setattr(storage, "delete", AsyncMock(side_effect=[OSError("disk on fire"), 1, 2]))
    failing = storage.delete

    with caplog.at_level(logging.INFO, logger=sweep.__name__):
        await sweep_orphan_files(ctx)

    assert failing.await_count == 3
    assert "disk on fire" in caplog.text
    assert "deleted=2 failed=1" in caplog.text

    monkeypatch.setattr(storage, "delete", delete)
    await sweep_orphan_files(ctx)
    assert not any(_exists(storage, key) for key in keys)


def test_worker_runs_the_sweep_hourly() -> None:
    from trip_tracker.worker import settings

    [job] = [j for j in settings["cron_jobs"] if j.function is sweep_orphan_files]
    assert job.cron == "30 * * * *"
    # saq's default is 10 s, too short for a large documents directory.
    assert job.timeout == 300
    assert sweep_orphan_files in settings["functions"]


# ---------------------------------------------------------------------------
# Mass-deletion guard
# ---------------------------------------------------------------------------


async def _add_orphans(storage: LocalFsStorage, count: int) -> list[str]:
    keys = [await _put(storage, f"orphan {i}".encode()) for i in range(count)]
    for key in keys:
        _age(storage, key, _PAST_GRACE)
    return keys


def _errors(caplog: pytest.LogCaptureFixture) -> list[str]:
    return [r.getMessage() for r in caplog.records if r.levelno == logging.ERROR]


@pytest.mark.asyncio
@pytest.mark.parametrize("override", ["0", "1"])
async def test_empty_documents_table_stops_the_sweep(
    db_session,
    ctx,
    storage,
    override: str,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """The unrestored-database case. The override covers only the threshold."""
    monkeypatch.setenv("SWEEP_ALLOW_MASS_DELETE", override)
    ctx["settings"] = Settings()
    [key] = await _add_orphans(storage, 1)

    await sweep_orphan_files(ctx)

    assert _exists(storage, key)
    [error] = _errors(caplog)
    assert "documents table is empty" in error


@pytest.mark.asyncio
async def test_empty_table_and_empty_storage_is_not_an_error(
    db_session, ctx, caplog: pytest.LogCaptureFixture
) -> None:
    """A fresh install."""
    await sweep_orphan_files(ctx)
    assert _errors(caplog) == []


@pytest.mark.asyncio
async def test_sweep_refuses_to_delete_more_than_half_the_files(
    db_session, ctx, storage, caplog: pytest.LogCaptureFixture
) -> None:
    await _add_referenced(db_session, storage, 2)
    orphans = await _add_orphans(storage, 3)

    await sweep_orphan_files(ctx)

    assert all(_exists(storage, key) for key in orphans)
    [error] = _errors(caplog)
    assert "3 of 5" in error
    assert "SWEEP_ALLOW_MASS_DELETE" in error


@pytest.mark.asyncio
async def test_sweep_deletes_exactly_half_the_files(db_session, ctx, storage) -> None:
    await _add_referenced(db_session, storage, 2)
    orphans = await _add_orphans(storage, 2)

    await sweep_orphan_files(ctx)

    assert not any(_exists(storage, key) for key in orphans)


@pytest.mark.asyncio
async def test_threshold_ignores_orphans_within_the_grace_period(db_session, ctx, storage) -> None:
    """They wouldn't be deleted, so they don't count towards the 50%."""
    await _add_referenced(db_session, storage, 1)
    [old] = await _add_orphans(storage, 1)
    fresh = [await _put(storage, c) for c in (b"new 1", b"new 2")]

    await sweep_orphan_files(ctx)

    assert not _exists(storage, old)
    assert all(_exists(storage, key) for key in fresh)


@pytest.mark.asyncio
async def test_override_allows_deleting_more_than_half(
    db_session, ctx, storage, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("SWEEP_ALLOW_MASS_DELETE", "1")
    ctx["settings"] = Settings()
    [kept] = await _add_referenced(db_session, storage, 1)
    orphans = await _add_orphans(storage, 3)

    await sweep_orphan_files(ctx)

    assert not any(_exists(storage, key) for key in orphans)
    assert _exists(storage, kept)


# ---------------------------------------------------------------------------
# --dry-run
# ---------------------------------------------------------------------------


def _email_with(pdf: bytes, message_id: str) -> RawEmail:
    msg = EmailMessage()
    msg["Subject"] = "Tickets"
    msg.set_content("attached")
    msg.add_attachment(pdf, maintype="application", subtype="pdf", filename="t.pdf")
    return RawEmail(
        to_address="x@trips.example.com",
        from_address="noreply@example.com",
        message_id=message_id,
        mime_blob=msg.as_bytes(),
        headers={},
    )


def _line(report: str, key: str) -> str:
    [line] = [ln for ln in report.splitlines() if key in ln]
    return line


@pytest.mark.asyncio
async def test_dry_run_reports_orphans_and_deletes_nothing(db_session, ctx, storage) -> None:
    referenced = await _add_referenced(db_session, storage, 3)
    emailed_pdf = b"%PDF-1.4 emailed"
    emailed, uploaded = await _put(storage, emailed_pdf), await _put(storage, b"%PDF-1.4 up")
    for key in (emailed, uploaded):
        os.utime(_path(storage, key), (1_700_000_000, 1_700_000_000))
    fresh = await _put(storage, b"%PDF-1.4 fresh")
    raw = _email_with(emailed_pdf, "<dry-1@x>")
    db_session.add_all([_email_with(b"%PDF-1.4 other", "<dry-2@x>"), raw])
    await db_session.commit()

    report = await sweep.dry_run_report(ctx)

    assert "16 bytes" in _line(report, emailed)
    assert "2023-11-14T22:13:20+00:00" in _line(report, emailed)
    assert f"in raw email {raw.id}" in _line(report, emailed)
    assert "not in any raw email" in _line(report, uploaded)
    assert "kept for now" in _line(report, fresh)
    assert not any(key in report for key in referenced)
    assert "Would delete 2 of 6 stored files (27 bytes)" in report
    assert "1 of them recoverable from raw emails" in report
    assert "1 more within the grace period" in report
    assert all(_exists(storage, key) for key in (emailed, uploaded, fresh, *referenced))


@pytest.mark.asyncio
async def test_dry_run_reports_a_nested_pdf_as_recoverable(db_session, ctx, storage) -> None:
    await _add_referenced(db_session, storage)
    key = await _put(storage)
    _age(storage, key, _PAST_GRACE)
    raw = _email_with(b"", "<nested@x>")
    raw.mime_blob = apple_mail_forward(("ticket.pdf", _PDF))
    db_session.add(raw)
    await db_session.commit()

    report = await sweep.dry_run_report(ctx)

    assert f"in raw email {raw.id}" in _line(report, key)
    assert "1 of them recoverable from raw emails" in report


@pytest.mark.asyncio
async def test_dry_run_says_when_the_guard_would_stop_the_sweep(db_session, ctx, storage) -> None:
    [key] = await _add_orphans(storage, 1)
    report = await sweep.dry_run_report(ctx)
    assert key in report
    assert "documents table is empty" in report


@pytest.mark.asyncio
async def test_dry_run_command(db_session, db_url: str, storage) -> None:
    """A real `python -m` run: only a fresh interpreter shows a missing import."""
    await _add_referenced(db_session, storage, 1)
    [key] = await _add_orphans(storage, 1)

    def run(*args: str) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            [sys.executable, "-m", "trip_tracker.documents.sweep", *args],
            env=os.environ | {"DATABASE_URL": db_url},
            capture_output=True,
            text=True,
            check=False,
        )

    result = run("--dry-run")
    assert result.returncode == 0, result.stderr
    assert key in result.stdout
    assert "Would delete 1 of 2 stored files" in result.stdout

    assert run().returncode == 2, "without the flag it refuses rather than sweeping"
    assert _exists(storage, key)


@pytest.mark.asyncio
async def test_dry_run_prints_using_the_environments_settings(
    db_session,
    db_url: str,
    storage,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.setenv("DATABASE_URL", db_url)
    await _add_referenced(db_session, storage, 1)
    [key] = await _add_orphans(storage, 1)

    await sweep._dry_run()

    assert key in capsys.readouterr().out
    assert _exists(storage, key)


@pytest.mark.asyncio
async def test_email_lookup_ignores_non_pdfs_and_stops_once_all_are_found(
    db_session, ctx, storage, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Ingest never stores a non-PDF attachment, so re-parsing couldn't restore one."""
    not_pdf, pdf = await _put(storage, b"plain"), await _put(storage, _PDF)
    db_session.add(_email_with(b"plain", "<look-1@x>"))
    await db_session.commit()
    assert await sweep._find_in_raw_emails(ctx["engine"], {not_pdf}) == {}

    db_session.add_all([_email_with(_PDF, f"<look-{i}@x>") for i in (2, 3, 4)])
    await db_session.commit()
    parsed: list[bytes] = []
    extract = sweep.extract_attachments
    monkeypatch.setattr(
        sweep, "extract_attachments", lambda blob: parsed.append(blob) or extract(blob)
    )
    assert set(await sweep._find_in_raw_emails(ctx["engine"], {pdf})) == {pdf}
    assert len(parsed) < 4
