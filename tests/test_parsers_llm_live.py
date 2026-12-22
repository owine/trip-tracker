"""Live-LLM smoke test: real Haiku call to verify prompt + tool schema.

Marked @pytest.mark.live_llm. Skipped in CI. Run locally before each release:

    ANTHROPIC_API_KEY=sk-... uv run pytest -m live_llm -v
"""

from __future__ import annotations

import os
from email.message import EmailMessage

import pytest

from trip_tracker.config import Settings
from trip_tracker.parsers.llm import LLMClient, LLMOutcome, parse_with_llm

# Read at import: conftest's autouse fixture swaps in a placeholder key per test.
_REAL_API_KEY = os.getenv("ANTHROPIC_API_KEY", "sk-ant-test")

pytestmark = [
    pytest.mark.live_llm,
    pytest.mark.skipif(
        _REAL_API_KEY == "sk-ant-test",
        reason="needs a real ANTHROPIC_API_KEY (test placeholder doesn't suffice)",
    ),
]


@pytest.fixture(autouse=True)
def _use_real_api_key(monkeypatch: pytest.MonkeyPatch, _set_required_env: None) -> None:
    monkeypatch.setenv("ANTHROPIC_API_KEY", _REAL_API_KEY)


async def _parse(*, subject: str, from_: str, date: str, body: str) -> LLMOutcome:
    msg = EmailMessage()
    msg["Subject"] = subject
    msg["From"] = from_
    msg["To"] = "oliver@trips.example.com"
    msg["Date"] = date
    msg.set_content(body)
    client = LLMClient(Settings())
    try:
        return await parse_with_llm(client, msg, hint=None)
    finally:
        await client._client.close()


@pytest.mark.asyncio
async def test_haiku_round_trip_with_canonical_email() -> None:
    outcome = await _parse(
        subject="Your AirExample flight on 2026-06-01",
        from_="confirmations@airexample.com",
        date="Mon, 04 May 2026 10:00:00 +0000",
        body=(
            "Confirmation: ABC123\n"
            "Flight: AE42, JFK -> CDG\n"
            "Departs 2026-06-01 09:00 EDT, arrives 2026-06-01 22:00 CEST\n"
            "Seat: 12A\n"
        ),
    )

    assert outcome.result.source == "llm:haiku-5-5"
    assert outcome.result.confidence <= 0.85
    assert len(outcome.result.segments) >= 1
    seg = outcome.result.segments[0]
    assert seg.type == "flight"
    # Clustering, dedup, maps and ICS read these keys.
    assert seg.start_location is not None
    assert seg.end_location is not None
    assert (seg.start_location["iata"], seg.start_location["city"]) == ("JFK", "New York")
    assert (seg.end_location["iata"], seg.end_location["city"]) == ("CDG", "Paris")
    assert seg.details["flight_number"] == "AE42"


@pytest.mark.asyncio
async def test_sender_address_is_not_used_as_provider() -> None:
    outcome = await _parse(
        subject="Rental confirmed",
        from_="c@carexample.com",
        date="Mon, 04 May 2026 10:00:00 +0000",
        body=(
            "Confirmation R5512. Pickup: Denver Airport, Jun 1 2026 10:00 AM. "
            "Return: Boulder, Jun 3 2026 5:00 PM. Midsize SUV.\n"
        ),
    )
    (seg,) = outcome.result.segments
    assert "@" not in (seg.provider or "")
    assert ".com" not in (seg.provider or "")


@pytest.mark.asyncio
async def test_past_trip_is_still_extracted() -> None:
    outcome = await _parse(
        subject="Fwd: Your flight",
        from_="Icelandair <no-reply@icelandair.is>",
        date="Tue, 12 Aug 2025 10:00:00 +0000",
        body=(
            "Booking OLD123. FI 688 Reykjavik KEF to Denver DEN 2025-06-01 17:00, "
            "arriving 18:45. Thank you for having flown with us.\n"
        ),
    )
    (seg,) = outcome.result.segments
    assert seg.provider == "Icelandair"
