"""Backfill of PDFs that ingest missed in already-parsed emails (documents/backfill.py)."""

from __future__ import annotations

import os
import subprocess
import sys
import uuid
from collections.abc import AsyncIterator, Awaitable, Callable
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import pytest
import pytest_asyncio
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine

from tests.forwarded_mail import apple_mail_forward
from trip_tracker.config import Settings
from trip_tracker.documents import backfill
from trip_tracker.documents.storage import LocalFsStorage
from trip_tracker.models.document import Document
from trip_tracker.models.expense import Expense
from trip_tracker.models.forwarding_alias import ForwardingAlias
from trip_tracker.models.raw_email import RawEmail
from trip_tracker.models.segment import Segment
from trip_tracker.models.trip import Trip
from trip_tracker.models.user import User

PDF = b"%PDF-1.4\nticket\n"
TICKET = ("ticket-ABC123.pdf", PDF)

Run = Callable[..., Awaitable[str]]

_real_build_queue = backfill._build_queue  # the `queue` fixture replaces it


@pytest.fixture(autouse=True)
def queue(monkeypatch: pytest.MonkeyPatch) -> MagicMock:
    mock = MagicMock(enqueue=AsyncMock(), disconnect=AsyncMock())
    monkeypatch.setattr(backfill, "_build_queue", lambda _settings: mock)
    return mock


@pytest.fixture
def meili_sync(monkeypatch: pytest.MonkeyPatch) -> AsyncMock:
    mock = AsyncMock()
    monkeypatch.setattr(backfill, "enqueue_meili_sync", mock)
    return mock


@pytest_asyncio.fixture
async def run(db_url: str) -> AsyncIterator[Run]:
    engine = create_async_engine(db_url)

    async def _run(*, dry_run: bool = False) -> str:
        return await backfill.backfill_documents(engine, Settings(), dry_run=dry_run)

    yield _run
    await engine.dispose()


@pytest_asyncio.fixture
async def owner(db_session: AsyncSession) -> User:
    return await _user(db_session, "oliver")


async def _user(db: AsyncSession, name: str) -> User:
    user = User(oidc_subject=name, email=f"{name}@x.com", display_name=name)
    db.add(user)
    await db.flush()
    db.add(ForwardingAlias(local_part=name, user_id=user.id))
    await db.commit()
    return user


async def _email(
    db: AsyncSession,
    *pdfs: tuple[str, bytes],
    n: int = 1,
    status: str = "parsed",
    to: str = "Oliver@trips.example.com",
) -> RawEmail:
    """The nth email received."""
    raw = RawEmail(
        received_at=datetime(2026, 1, 1, tzinfo=UTC) + timedelta(days=n),
        to_address=to,
        from_address="traveler@example.com",
        message_id=f"<backfill-{n}@test>",
        mime_blob=apple_mail_forward(*pdfs),
        headers={},
        parse_status=status,
    )
    db.add(raw)
    await db.commit()
    return raw


async def _segment(
    db: AsyncSession, raw: RawEmail, owner: User, *, conf: str = "ABC123", trip: Trip | None = None
) -> Segment:
    if trip is None:
        trip = Trip(
            title="T", start_date=date(2026, 6, 1), end_date=date(2026, 6, 2), created_by=owner.id
        )
        db.add(trip)
        await db.flush()
    segment = Segment(
        trip_id=trip.id,
        owner_user_id=owner.id,
        type="train",
        status="confirmed",
        confirmation_number=conf,
        start_at=datetime(2026, 6, 1, 13, tzinfo=UTC),
        start_tz="UTC",
        start_location={},
        end_location={},
        details={},
        parse_source="rules:test",
        parse_confidence=0.9,
        raw_email_id=raw.id,
    )
    db.add(segment)
    await db.commit()
    return segment


async def _docs(db: AsyncSession) -> list[Document]:
    """Fresh from the database: the backfill commits in its own session."""
    stmt = select(Document).execution_options(populate_existing=True)
    return list((await db.execute(stmt)).scalars())


def _files() -> list[Path]:
    return [p for p in Path(Settings().documents_dir).rglob("*") if p.is_file()]


def _state(doc: Document) -> tuple[Any, ...]:
    return (doc.id, doc.raw_email_id, doc.segment_id, doc.trip_id, doc.filename, doc.updated_at)


@pytest.mark.asyncio
async def test_saves_links_and_enqueues_a_missed_pdf(db_session, run, owner, queue) -> None:
    raw = await _email(db_session, TICKET)
    segment = await _segment(db_session, raw, owner)

    report = await run()

    [doc] = await _docs(db_session)
    assert (doc.owner_user_id, doc.raw_email_id) == (owner.id, raw.id)
    assert (doc.segment_id, doc.trip_id) == (segment.id, segment.trip_id)
    assert [p.read_bytes() for p in _files()] == [PDF]
    queue.enqueue.assert_awaited_once_with("extract_document", document_id=str(doc.id))
    queue.disconnect.assert_awaited_once()
    assert f"raw email {raw.id}: ticket-ABC123.pdf" in report
    assert f"linked to segment {segment.id}" in report
    assert "Saved 1 new documents" in report


@pytest.mark.asyncio
async def test_leaves_everything_else_alone(db_session, run, owner) -> None:
    raw = await _email(db_session, TICKET, status="review")
    await _segment(db_session, raw, owner)

    await run()

    await db_session.refresh(raw)
    assert raw.parse_status == "review"
    for model, count in ((Segment, 1), (Trip, 1), (Expense, 0)):
        assert await db_session.scalar(select(func.count()).select_from(model)) == count


@pytest.mark.asyncio
async def test_dry_run_reports_the_same_and_writes_nothing(db_session, run, owner, queue) -> None:
    raw = await _email(db_session, TICKET)
    segment = await _segment(db_session, raw, owner)
    await _email(db_session, TICKET, n=2, status="duplicate")

    report = await run(dry_run=True)

    assert await _docs(db_session) == []
    assert _files() == []
    queue.enqueue.assert_not_awaited()
    assert f"linked to segment {segment.id}" in report
    assert "Would save 1 new documents" in report
    details = report.splitlines()[:-1]
    assert (await run()).splitlines()[:-1] == details


@pytest.mark.asyncio
@pytest.mark.parametrize("duplicate_first", [True, False])
async def test_pdf_in_several_emails_belongs_to_the_one_whose_segment_matches(
    db_session, run, owner, duplicate_first: bool
) -> None:
    """Re-forwards share one row (unique on owner and sha256) but have no
    segments of their own, so the order must not decide whether it's linked."""
    await _email(db_session, TICKET, n=1 if duplicate_first else 3, status="duplicate")
    original = await _email(db_session, TICKET, n=2)
    segment = await _segment(db_session, original, owner)

    await run()

    [doc] = await _docs(db_session)
    assert (doc.raw_email_id, doc.segment_id) == (original.id, segment.id)


@pytest.mark.asyncio
async def test_second_run_changes_nothing(db_session, run, owner) -> None:
    original = await _email(db_session, TICKET, ("other.pdf", b"%PDF-1.4 other"))
    await _segment(db_session, original, owner)
    await _email(db_session, TICKET, n=2, status="duplicate")
    await run()
    before = sorted(map(_state, await _docs(db_session)))

    report = await run()

    assert sorted(map(_state, await _docs(db_session))) == before
    assert len(before) == 2
    assert "Saved 0 new documents" in report


@pytest.mark.asyncio
async def test_document_the_user_unlinked_or_uploaded_is_not_relinked(
    db_session, run, owner
) -> None:
    """Both have a trip but no segment."""
    raw = await _email(db_session, TICKET)
    await _segment(db_session, raw, owner)
    await run()
    [doc] = await _docs(db_session)
    doc.segment_id = None
    await db_session.commit()

    await run()

    [doc] = await _docs(db_session)
    assert doc.segment_id is None


@pytest.mark.asyncio
async def test_rerun_enqueues_extraction_that_never_ran(db_session, run, owner, queue) -> None:
    await _email(db_session, TICKET)
    queue.enqueue.side_effect = ConnectionError("redis is down")
    with pytest.raises(ConnectionError):
        await run()
    queue.disconnect.assert_awaited_once()
    [doc] = await _docs(db_session)

    queue.enqueue.reset_mock(side_effect=True)
    await run()
    queue.enqueue.assert_awaited_once_with("extract_document", document_id=str(doc.id))

    doc.extract_status = "extracted"
    await db_session.commit()
    queue.enqueue.reset_mock()
    await run()
    queue.enqueue.assert_not_awaited()


@pytest.mark.asyncio
async def test_linking_an_already_extracted_document_updates_search(
    db_session, run, owner, queue, meili_sync
) -> None:
    """Extraction normally indexes the document, but it won't run again."""
    raw = await _email(db_session, TICKET)
    await run()
    [doc] = await _docs(db_session)
    doc.extract_status = "extracted"
    await _segment(db_session, raw, owner)
    queue.enqueue.reset_mock()

    await run()

    [doc] = await _docs(db_session)
    assert doc.segment_id is not None
    queue.enqueue.assert_not_awaited()
    meili_sync.assert_awaited_once()
    assert meili_sync.await_args.kwargs == {"entity": "document", "entity_id": doc.id}


@pytest.mark.asyncio
async def test_email_without_an_alias_is_skipped_and_reported(db_session, run, owner) -> None:
    raw = await _email(db_session, TICKET, status="no_segments", to="nobody@trips.example.com")

    report = await run()

    assert await _docs(db_session) == []
    assert f"raw email {raw.id}: skipped, no forwarding alias" in report
    assert "1 emails skipped" in report


@pytest.mark.asyncio
async def test_other_attachments_are_ignored(db_session, run, owner) -> None:
    await _email(db_session, ("not-really.pdf", b"PK zip"), TICKET)
    await run()
    assert [doc.filename for doc in await _docs(db_session)] == [TICKET[0]]


@pytest.mark.asyncio
async def test_email_deleted_during_the_run_is_passed_over(db_session) -> None:
    result = backfill._Result()
    await backfill._backfill_email(db_session, None, uuid.uuid4(), result)
    assert result == backfill._Result()


def test_queue_uses_the_configured_redis(monkeypatch: pytest.MonkeyPatch) -> None:
    from_url = MagicMock()
    monkeypatch.setattr(backfill.Queue, "from_url", from_url)
    settings = Settings()
    assert _real_build_queue(settings) is from_url.return_value
    from_url.assert_called_once_with(settings.redis_url)


@pytest.mark.asyncio
async def test_pending_emails_are_left_to_the_worker(db_session, run, owner) -> None:
    await _email(db_session, TICKET, status="pending")
    await run()
    assert await _docs(db_session) == []


@pytest.mark.asyncio
async def test_never_links_to_another_users_segment(db_session, run, owner) -> None:
    """The alias may have moved to someone else since the email was parsed."""
    raw = await _email(db_session, TICKET)
    await _segment(db_session, raw, await _user(db_session, "previous-owner"))

    report = await run()

    [doc] = await _docs(db_session)
    assert (doc.owner_user_id, doc.segment_id, doc.trip_id) == (owner.id, None, None)
    assert "no matching segment" in report


@pytest.mark.asyncio
async def test_failed_write_stops_the_run_and_a_rerun_finishes(
    db_session, run, owner, monkeypatch: pytest.MonkeyPatch
) -> None:
    await _email(db_session, TICKET)
    with monkeypatch.context() as m:
        m.setattr(LocalFsStorage, "put", AsyncMock(side_effect=PermissionError("read-only")))
        with pytest.raises(PermissionError):
            await run()
    assert await _docs(db_session) == [], "no row without its file"

    await run()
    assert len(await _docs(db_session)) == 1
    assert len(_files()) == 1


def _dry_run_in_a_fresh_interpreter(db_url: str) -> subprocess.CompletedProcess[str]:
    """Only a real `python -m` run shows a missing import."""
    return subprocess.run(
        [sys.executable, "-m", "trip_tracker.documents.backfill", "--dry-run"],
        env=os.environ | {"DATABASE_URL": db_url},
        capture_output=True,
        text=True,
        check=False,
    )


@pytest.mark.asyncio
async def test_command(
    db_session,
    db_url: str,
    owner,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    await _email(db_session, TICKET)

    result = _dry_run_in_a_fresh_interpreter(db_url)
    assert result.returncode == 0, result.stderr
    assert "Would save 1 new documents" in result.stdout
    assert await _docs(db_session) == []

    monkeypatch.setenv("DATABASE_URL", db_url)
    await backfill._run(dry_run=False)
    assert "Saved 1 new documents" in capsys.readouterr().out
    assert len(await _docs(db_session)) == 1


# ---------------------------------------------------------------------------
# No filename match: fall back to the email's trip
# ---------------------------------------------------------------------------

UNNAMED = ("Electronic_ticket.pdf", PDF)


@pytest.mark.asyncio
async def test_unmatched_pdf_is_attached_to_the_emails_only_trip(db_session, run, owner) -> None:
    raw = await _email(db_session, UNNAMED)
    first = await _segment(db_session, raw, owner)
    trip = await db_session.get(Trip, first.trip_id)
    await _segment(db_session, raw, owner, conf="XYZ789", trip=trip)

    preview = await run(dry_run=True)
    assert await _docs(db_session) == []
    report = await run()

    [doc] = await _docs(db_session)
    assert (doc.trip_id, doc.segment_id, doc.raw_email_id) == (trip.id, None, raw.id)
    assert f"attached to trip {trip.id}" in report
    assert "1 attached to a trip only" in report
    assert preview.splitlines()[:-1] == report.splitlines()[:-1]


@pytest.mark.asyncio
@pytest.mark.parametrize("segments", [0, 2])
async def test_unmatched_pdf_stays_unlinked_without_exactly_one_trip(
    db_session, run, owner, segments: int
) -> None:
    raw = await _email(db_session, UNNAMED)
    for _ in range(segments):
        await _segment(db_session, raw, owner)

    await run()

    [doc] = await _docs(db_session)
    assert (doc.trip_id, doc.segment_id) == (None, None)


@pytest.mark.asyncio
@pytest.mark.parametrize("match_first", [True, False])
async def test_segment_match_in_any_email_beats_the_trip_fallback(
    db_session, run, owner, match_first: bool
) -> None:
    unmatched = await _email(db_session, UNNAMED, n=2)
    await _segment(db_session, unmatched, owner, conf="XYZ789")
    matching = await _email(db_session, TICKET, n=1 if match_first else 3)
    segment = await _segment(db_session, matching, owner)

    report = await run()

    [doc] = await _docs(db_session)
    assert (doc.segment_id, doc.trip_id) == (segment.id, segment.trip_id)
    assert doc.raw_email_id == matching.id
    assert "attached to trip" not in report

    before = _state(doc)
    await run()
    assert [_state(d) for d in await _docs(db_session)] == [before]


@pytest.mark.asyncio
async def test_second_run_keeps_the_trip_fallback(db_session, run, owner) -> None:
    """Including when two emails would each pick a different trip."""
    for n in (1, 2):
        raw = await _email(db_session, UNNAMED, n=n)
        await _segment(db_session, raw, owner)
    await run()
    [before] = map(_state, await _docs(db_session))
    assert before[3] is not None

    report = await run()

    assert [_state(d) for d in await _docs(db_session)] == [before]
    assert "0 attached to a trip only" in report


@pytest.mark.asyncio
async def test_trip_fallback_updates_search_for_an_extracted_document(
    db_session, run, owner, meili_sync
) -> None:
    raw = await _email(db_session, UNNAMED)
    await run()
    [doc] = await _docs(db_session)
    doc.extract_status = "extracted"
    segment = await _segment(db_session, raw, owner)

    await run()

    [doc] = await _docs(db_session)
    assert doc.trip_id == segment.trip_id
    meili_sync.assert_awaited_once()
    assert meili_sync.await_args.kwargs == {"entity": "document", "entity_id": doc.id}
