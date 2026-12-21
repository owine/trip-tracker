"""parsers/llm.py::_msg_to_text — the text handed to Haiku."""

from __future__ import annotations

from email.message import EmailMessage
from email.mime.application import MIMEApplication
from email.mime.multipart import MIMEMultipart
from email.mime.text import MIMEText

from trip_tracker.parsers.llm import _msg_to_text


def _headers(m: EmailMessage | MIMEMultipart) -> None:
    m["Subject"] = "Your booking"
    m["From"] = "bookings@vendor.example"
    m["To"] = "me@example.com"
    m["Date"] = "Mon, 01 Jun 2026 10:00:00 +0000"


def test_headers_lead_the_text() -> None:
    m = EmailMessage()
    _headers(m)
    m.set_content("hello")

    lines = _msg_to_text(m).splitlines()

    assert lines[:5] == [
        "Subject: Your booking",
        "From: bookings@vendor.example",
        "To: me@example.com",
        "Date: Mon, 01 Jun 2026 10:00:00 +0000",
        "",
    ]
    assert "hello" in lines


def test_multipart_uses_first_text_plain_part_only() -> None:
    m = MIMEMultipart("alternative")
    _headers(m)
    m.attach(MIMEText("<p>HTML version</p>", "html", "utf-8"))
    m.attach(MIMEText("Plain one", "plain", "utf-8"))
    m.attach(MIMEText("Plain two", "plain", "utf-8"))

    text = _msg_to_text(m)

    assert "Plain one" in text
    assert "Plain two" not in text
    assert "HTML version" not in text


def test_multipart_without_text_plain_yields_headers_only() -> None:
    m = MIMEMultipart("mixed")
    _headers(m)
    m.attach(MIMEText("<p>only html</p>", "html", "utf-8"))
    m.attach(MIMEApplication(b"%PDF-1.4", "pdf"))

    text = _msg_to_text(m)

    assert text.endswith("Date: Mon, 01 Jun 2026 10:00:00 +0000\n")
    assert "only html" not in text


def test_multipart_decodes_latin1_part() -> None:
    m = MIMEMultipart("mixed")
    _headers(m)
    m.attach(MIMEText("Hôtel Ritz - Genève, 50 €", "plain", "iso-8859-15"))
    m.attach(MIMEApplication(b"%PDF-1.4", "pdf"))

    assert "Hôtel Ritz - Genève, 50 €" in _msg_to_text(m)


def test_multipart_decodes_shift_jis_part() -> None:
    m = MIMEMultipart("mixed")
    _headers(m)
    m.attach(MIMEText("東京駅 から 新大阪駅", "plain", "shift_jis"))

    assert "東京駅 から 新大阪駅" in _msg_to_text(m)


def test_single_part_windows_1252_body_is_decoded() -> None:
    m = MIMEText("Café “Le Train Bleu” \u2013 Gare de Lyon", "plain", "cp1252")
    _headers(m)

    assert "Café “Le Train Bleu” \u2013 Gare de Lyon" in _msg_to_text(m)


def test_undecodable_bytes_are_replaced_not_raised() -> None:
    """A part that lies about its charset degrades to U+FFFD instead of failing."""
    m = EmailMessage()
    _headers(m)
    m["Content-Type"] = 'text/plain; charset="utf-8"'
    m["Content-Transfer-Encoding"] = "8bit"
    m.set_payload(b"Gen\xe8ve departure")

    text = _msg_to_text(m)

    assert "Gen\ufffdve departure" in text


def test_single_part_html_is_included() -> None:
    m = MIMEText("<b>Seat 12A</b>", "html", "utf-8")
    _headers(m)

    assert "<b>Seat 12A</b>" in _msg_to_text(m)


def test_single_part_non_text_body_is_skipped() -> None:
    m = MIMEApplication(b"%PDF-1.4 binary", "pdf")
    _headers(m)

    assert "PDF" not in _msg_to_text(m)


def test_missing_headers_render_empty() -> None:
    m = EmailMessage()
    m.set_content("x")

    assert _msg_to_text(m).splitlines()[:4] == ["Subject: ", "From: ", "To: ", "Date: "]
