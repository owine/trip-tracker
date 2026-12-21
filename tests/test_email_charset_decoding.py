"""Body decoding must survive charset labels Python doesn't know.

`bytes.decode(charset, errors="replace")` only replaces undecodable BYTES; an
unknown codec NAME raises LookupError before any byte is read. `unknown-8bit`
is a real-world label (Python's own email package emits it for undeclared
8-bit text), and mislabelled vendor mail is common.
"""

from __future__ import annotations

from email import message_from_bytes, policy
from email.message import EmailMessage
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from sqlalchemy.ext.asyncio import AsyncSession

from trip_tracker.models.raw_email import RawEmail
from trip_tracker.models.user import User
from trip_tracker.parsers._email_text import decode_text_payload, extract_text
from trip_tracker.parsers.dispatch import dispatch_parse
from trip_tracker.parsers.forwarded import effective_from
from trip_tracker.parsers.jsonld import _extract_html
from trip_tracker.parsers.llm import LLMClient, _msg_to_text

_BODY = b"Flight AF1234 to Gen\xe8ve"


def _mime(content_type: str, charset: str, body: bytes = _BODY, *, multipart: bool) -> bytes:
    part = (
        (
            f'Content-Type: {content_type}; charset="{charset}"\r\n'
            "Content-Transfer-Encoding: 8bit\r\n\r\n"
        ).encode()
        + body
        + b"\r\n"
    )
    head = b"Subject: Booking\r\nFrom: Vendor <bookings@vendor.example>\r\nMIME-Version: 1.0\r\n"
    if not multipart:
        return head + part
    return (
        head + b"Content-Type: multipart/mixed; boundary=XX\r\n\r\n--XX\r\n" + part + b"--XX--\r\n"
    )


def _msg(content_type: str, charset: str, *, multipart: bool) -> EmailMessage:
    raw = _mime(content_type, charset, multipart=multipart)
    msg = message_from_bytes(raw, policy=policy.default)
    assert isinstance(msg, EmailMessage)
    return msg


# --- decode_text_payload ----------------------------------------------------


def test_decode_uses_declared_charset() -> None:
    assert decode_text_payload(_BODY, "iso-8859-1") == "Flight AF1234 to Genève"


def test_decode_unknown_charset_falls_back_to_utf8_with_replacement() -> None:
    assert decode_text_payload(_BODY, "unknown-8bit") == "Flight AF1234 to Gen\ufffdve"


def test_decode_missing_charset_is_utf8() -> None:
    assert decode_text_payload("Genève".encode(), None) == "Genève"


# --- every body-decoding site -------------------------------------------------

_UNKNOWN = ["unknown-8bit", "x-no-such-charset"]


@pytest.mark.parametrize("charset", _UNKNOWN)
@pytest.mark.parametrize("multipart", [True, False])
def test_extract_text_survives_unknown_charset(charset: str, multipart: bool) -> None:
    assert "Flight AF1234" in extract_text(_msg("text/plain", charset, multipart=multipart))


@pytest.mark.parametrize("charset", _UNKNOWN)
@pytest.mark.parametrize("multipart", [True, False])
def test_msg_to_text_survives_unknown_charset(charset: str, multipart: bool) -> None:
    assert "Flight AF1234" in _msg_to_text(_msg("text/plain", charset, multipart=multipart))


@pytest.mark.parametrize("charset", _UNKNOWN)
@pytest.mark.parametrize("multipart", [True, False])
def test_jsonld_extract_html_survives_unknown_charset(charset: str, multipart: bool) -> None:
    assert "Flight AF1234" in _extract_html(_msg("text/html", charset, multipart=multipart))


def test_effective_from_survives_unknown_charset() -> None:
    msg = _msg("text/plain", "unknown-8bit", multipart=True)
    assert effective_from(msg) == "Vendor <bookings@vendor.example>"


@pytest.mark.asyncio
async def test_dispatch_reaches_llm_with_body_for_unknown_charset() -> None:
    """Regression: this used to raise LookupError out of dispatch_parse (via
    effective_from), failing parse_raw_email on every retry."""
    response = MagicMock()
    response.content = [MagicMock(type="text")]  # model declined the tool
    response.usage = MagicMock(input_tokens=5, output_tokens=1)
    client = MagicMock(spec=LLMClient)
    client.call = AsyncMock(return_value=response)

    with patch("trip_tracker.parsers.dispatch.is_over_budget", new=AsyncMock(return_value=False)):
        await dispatch_parse(
            _msg("text/plain", "unknown-8bit", multipart=True),
            llm_client=client,
            db=MagicMock(),
            cap_cents=100,
        )

    client.call.assert_awaited_once()
    assert "Flight AF1234" in client.call.await_args.kwargs["user_content"]


# --- admin raw-email detail -------------------------------------------------


async def _raw(db: AsyncSession, blob: bytes) -> RawEmail:
    raw = RawEmail(
        to_address="alias@inbound.example.com",
        from_address="bookings@vendor.example",
        subject="Booking",
        message_id="<charset@test>",
        mime_blob=blob,
        headers={},
        parse_status="pending",
    )
    db.add(raw)
    await db.commit()
    return raw


@pytest.mark.parametrize(
    ("charset", "expected"),
    [
        ("iso-8859-1", "Flight AF1234 to Genève"),
        ("unknown-8bit", "Flight AF1234 to Gen\ufffdve"),
    ],
)
@pytest.mark.parametrize("multipart", [True, False])
@pytest.mark.asyncio
async def test_admin_raw_email_detail_decodes_declared_charset(
    db_session: AsyncSession,
    authenticated_client_factory,
    charset: str,
    expected: str,
    multipart: bool,
) -> None:
    admin = User(oidc_subject="adm", email="adm@x.com", display_name="Adm", is_admin=True)
    db_session.add(admin)
    await db_session.flush()
    raw = await _raw(db_session, _mime("text/plain", charset, multipart=multipart))

    async with authenticated_client_factory(admin) as client:
        r = await client.get(f"/admin/raw-emails/{raw.id}")

    assert r.status_code == 200
    assert expected in r.text
