"""Shared text/plain body extraction helper for vendor parsers.

Phase 2 Task 12 noted: 'The `_extract_text` helper is repeated; if a 3rd
parser duplicates it, refactor to parsers/_email_text.py then.' We have 11
duplicates now — consolidating.
"""

from __future__ import annotations

from email.message import EmailMessage


def decode_text_payload(payload: bytes, charset: str | None) -> str:
    """Decode a MIME text payload without ever raising.

    ``errors="replace"`` covers undecodable bytes but not an unknown charset
    *name* (``unknown-8bit``, typos, vendor inventions), which raises
    LookupError before decoding starts. Fall back to UTF-8 then, as the
    stdlib's ``email.contentmanager.get_text_content`` does.
    """
    try:
        return payload.decode(charset or "utf-8", errors="replace")
    except LookupError:
        return payload.decode("utf-8", errors="replace")


def extract_text(msg: EmailMessage) -> str:
    """Pull text/plain body from an email, handling multipart + charset."""
    if msg.is_multipart():
        for part in msg.walk():
            if part.get_content_type() == "text/plain":
                payload = part.get_payload(decode=True)
                if isinstance(payload, bytes):
                    return decode_text_payload(payload, part.get_content_charset())
    payload = msg.get_payload(decode=True)
    if isinstance(payload, bytes):
        return decode_text_payload(payload, msg.get_content_charset())
    return str(msg.get_payload() or "")
