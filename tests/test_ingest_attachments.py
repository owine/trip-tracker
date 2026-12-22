"""extract_attachments: which MIME parts count as attachments."""

from __future__ import annotations

from email.message import EmailMessage

import pytest

from tests.forwarded_mail import apple_mail_forward
from trip_tracker.ingest.attachments import extract_attachments

PDF = b"%PDF-1.4\none\n"
PDF_2 = b"%PDF-1.4\ntwo\n"
PNG = b"\x89PNG\r\n\x1a\n"


def _found(body: bytes) -> list[tuple[str, bytes]]:
    return [(a.filename, a.payload) for a in extract_attachments(body)]


def _raw_parts(*parts: bytes) -> bytes:
    """A multipart/mixed email from literal parts, for malformed ones that the
    email package refuses to build."""
    joined = b"".join(b"--b\n" + part + b"\n" for part in parts)
    return b"MIME-Version: 1.0\nContent-Type: multipart/mixed; boundary=b\n\n" + joined + b"--b--\n"


def _raw_pdf(disposition: bytes) -> bytes:
    return b"Content-Type: application/pdf\nContent-Disposition: " + disposition + b"\n\n" + PDF


@pytest.mark.parametrize("pdfs", [[("a.pdf", PDF)], [("a.pdf", PDF), ("b.pdf", PDF_2)]])
def test_finds_inline_pdfs_nested_in_an_apple_mail_forward(pdfs: list[tuple[str, bytes]]) -> None:
    """Only the PDFs: not the containers, the HTML or the text/calendar file."""
    assert _found(apple_mail_forward(*pdfs)) == pdfs


@pytest.mark.parametrize("subtype", ["pdf", "octet-stream"])
def test_finds_a_top_level_attachment(subtype: str) -> None:
    msg = EmailMessage()
    msg.set_content("Body text.")
    msg.add_attachment(PDF, maintype="application", subtype=subtype, filename="a.pdf")
    [att] = extract_attachments(msg.as_bytes())
    assert (att.filename, att.payload) == ("a.pdf", PDF)
    assert att.content_type == f"application/{subtype}"


@pytest.mark.parametrize("content_type", [b"application/octet-stream", b"x-unknown/pdf"])
def test_finds_a_nested_pdf_with_another_content_type(content_type: bytes) -> None:
    body = apple_mail_forward(("a.pdf", PDF)).replace(b"application/pdf", content_type)
    assert _found(body) == [("a.pdf", PDF)]


def test_finds_a_pdf_that_is_the_whole_email() -> None:
    msg = EmailMessage()
    msg.set_content(PDF, maintype="application", subtype="pdf", filename="a.pdf")
    assert _found(msg.as_bytes()) == [("a.pdf", PDF)]


def test_ignores_embedded_images() -> None:
    """With `inline`, and with only a Content-ID, as many senders do for logos."""
    body = _raw_parts(
        b"Content-Type: image/png\nContent-Disposition: inline; filename=logo.png\n\n" + PNG,
        b"Content-Type: image/png\nContent-ID: <bar>\n\n" + PNG,
        _raw_pdf(b"inline; filename=a.pdf"),
    )
    assert _found(body) == [("a.pdf", PDF)]


def test_finds_pdfs_inside_an_attached_email() -> None:
    """Forwarding "as attachment" wraps the original in message/rfc822. The
    parsers read segments from in there, so its tickets belong to them."""
    original = EmailMessage()
    original["Subject"] = "Your tickets"
    original.set_content("Attached.")
    original.add_attachment(PDF, maintype="application", subtype="pdf", filename="a.pdf")
    msg = EmailMessage()
    msg.set_content("See attached email.")
    msg.add_attachment(original)
    assert _found(msg.as_bytes()) == [("a.pdf", PDF)]


def test_malformed_parts_do_not_stop_the_others() -> None:
    body = _raw_parts(
        b"Content-Type: text/plain; charset=no-such-charset\n"
        b"Content-Disposition: attachment; filename=a.txt\n\nhi",
        b"Content-Type: multipart/mixed\n\nno boundary",
        _raw_pdf(b"inline; filename=ok.pdf"),
    )
    assert _found(body) == [("ok.pdf", PDF)]


def test_part_that_raises_is_skipped_and_logged(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """The email package has had parser bugs that raise on odd headers."""
    get_filename = EmailMessage.get_filename

    def _raise_for_bad(self: EmailMessage) -> str | None:
        name = get_filename(self)
        if name == "bad.pdf":
            raise IndexError("header parser bug")
        return name

    monkeypatch.setattr(EmailMessage, "get_filename", _raise_for_bad)
    assert _found(apple_mail_forward(("bad.pdf", PDF), ("ok.pdf", PDF_2))) == [("ok.pdf", PDF_2)]
    assert "header parser bug" in caplog.text


def test_filename_is_safe_to_store() -> None:
    """Postgres rejects NUL in text, which would fail the whole email."""
    [(filename, _)] = _found(_raw_parts(_raw_pdf(b"inline; filename*=utf-8''a%00b.pdf")))
    assert filename == "ab.pdf"


def test_missing_filename_gets_a_default() -> None:
    assert _found(_raw_parts(_raw_pdf(b"inline"))) == [("attachment", PDF)]
