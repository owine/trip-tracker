"""Extract attachments from a raw MIME body, at any depth."""

from __future__ import annotations

import email
import email.parser
import email.policy
import logging
from dataclasses import dataclass
from email.message import EmailMessage
from typing import cast

_logger = logging.getLogger(__name__)


@dataclass(frozen=True, slots=True)
class Attachment:
    filename: str
    content_type: str
    payload: bytes


def extract_attachments(body: bytes) -> list[Attachment]:
    """Return every non-text file in the email, however deeply it's nested.

    Parts marked "inline" are included, because Apple Mail marks real tickets
    that way. So are files inside an attached email (message/rfc822): the
    parsers read segments from those too. Skipped are containers, text and
    embedded images. Callers check the content with `is_pdf`, since the
    content type isn't reliable.

    A part that can't be read is logged and skipped.
    """
    msg = email.parser.BytesParser(policy=email.policy.default).parsebytes(body)
    out: list[Attachment] = []
    for part in msg.walk():
        try:
            attachment = _read_part(part)
        except Exception:  # the email package raises all sorts on malformed parts
            _logger.warning("skipping an unreadable email part", exc_info=True)
            continue
        if attachment is not None:
            out.append(attachment)
    return out


def _read_part(part: EmailMessage) -> Attachment | None:
    # The maintype check also catches a multipart without a boundary, which the
    # email package treats as a leaf.
    maintype = part.get_content_maintype()
    if part.is_multipart() or maintype in ("multipart", "text"):
        return None
    if maintype == "image" and part.get_content_disposition() != "attachment":
        return None
    # get_content() refuses unknown maintypes; this always gives bytes for a leaf.
    payload = cast(bytes, part.get_payload(decode=True))
    # An encoded filename can contain NUL, which Postgres rejects.
    filename = (part.get_filename() or "").replace("\0", "")
    return Attachment(
        filename=filename or "attachment",
        content_type=part.get_content_type(),
        payload=payload,
    )
