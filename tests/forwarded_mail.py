"""Synthetic emails shaped like the ones Apple Mail sends when forwarding."""

from __future__ import annotations

from email.mime.application import MIMEApplication
from email.mime.multipart import MIMEMultipart
from email.mime.text import MIMEText


def apple_mail_forward(*pdfs: tuple[str, bytes], message_id: str = "<fwd@test>") -> bytes:
    """multipart/alternative whose second branch is a multipart/mixed holding the
    HTML, the PDFs (marked inline) and a calendar file."""
    mixed = MIMEMultipart("mixed")
    mixed.attach(MIMEText("<p>Begin forwarded message:</p>", "html"))
    for filename, payload in pdfs:
        pdf = MIMEApplication(payload, "pdf")
        pdf.add_header("Content-Disposition", "inline", filename=filename)
        mixed.attach(pdf)
        mixed.attach(MIMEText("<br>", "html"))
    ics = MIMEText("BEGIN:VCALENDAR\nEND:VCALENDAR\n", "calendar")
    ics.add_header("Content-Disposition", "attachment", filename="trip.ics")
    mixed.attach(ics)
    mixed.attach(MIMEText("<p>Sent from my phone</p>", "html"))

    root = MIMEMultipart("alternative")
    root["From"] = "traveler@example.com"
    root["To"] = "oliver@trips.example.com"
    root["Subject"] = "Fwd: Your tickets"
    root["Message-ID"] = message_id
    root.attach(MIMEText("Begin forwarded message:", "plain"))
    root.attach(mixed)
    return root.as_bytes()
