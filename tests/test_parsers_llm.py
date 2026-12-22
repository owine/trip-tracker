"""LLM strategy with mocked Anthropic SDK."""

from __future__ import annotations

from email.message import EmailMessage
from unittest.mock import AsyncMock, MagicMock

import pytest

from trip_tracker.parsers.llm import LLMClient, parse_with_llm
from trip_tracker.schemas.llm import EXTRACT_SEGMENTS_TOOL


def _msg() -> EmailMessage:
    m = EmailMessage()
    m["Subject"] = "Sample"
    m["From"] = "x@y.com"
    m["To"] = "oliver@trips.example.com"
    m.set_content("Plain content for the LLM to read.")
    return m


def _fake_response(
    *,
    tool_input: dict,
    input_tokens: int = 100,
    output_tokens: int = 50,
    cache_creation_input_tokens: int | None = 0,
    cache_read_input_tokens: int | None = 0,
):
    """Build a MagicMock matching anthropic.types.Message shape."""
    block = MagicMock()
    block.type = "tool_use"
    block.name = "extract_segments"
    block.input = tool_input
    msg = MagicMock()
    msg.content = [block]
    msg.usage = MagicMock()
    msg.usage.input_tokens = input_tokens
    msg.usage.output_tokens = output_tokens
    msg.usage.cache_creation_input_tokens = cache_creation_input_tokens
    msg.usage.cache_read_input_tokens = cache_read_input_tokens
    msg.stop_reason = "tool_use"
    return msg


@pytest.mark.asyncio
async def test_parse_decodes_tool_use() -> None:
    client = MagicMock(spec=LLMClient)
    client.call = AsyncMock(
        return_value=_fake_response(
            tool_input={
                "segments": [
                    {
                        "type": "flight",
                        "status": "confirmed",
                        "start_at": "2026-06-01T09:00:00-04:00",
                        "start_tz": "America/New_York",
                        "end_at": "2026-06-01T22:00:00+02:00",
                        "end_tz": "Europe/Paris",
                        "start_location": {"iata": "JFK"},
                        "end_location": {"iata": "CDG"},
                        "details": {"flight_number": "DL44"},
                        "confirmation_number": "ABC123",
                        "provider": "Delta",
                    }
                ],
                "confidence": 0.9,  # will be clamped to 0.85
            },
            input_tokens=100,
            output_tokens=50,
        )
    )
    outcome = await parse_with_llm(client, _msg(), hint=None)
    assert outcome.result.confidence == 0.85
    assert outcome.result.source == "llm:haiku-5-5"
    assert len(outcome.result.segments) == 1
    assert outcome.input_tokens == 100
    assert outcome.output_tokens == 50


@pytest.mark.asyncio
async def test_parse_with_hint_appends_to_user_message() -> None:
    client = MagicMock(spec=LLMClient)
    client.call = AsyncMock(
        return_value=_fake_response(tool_input={"segments": [], "confidence": 0.9})
    )
    await parse_with_llm(client, _msg(), hint="This is a return flight")
    _args, kwargs = client.call.call_args
    user_msg = kwargs["user_content"]
    assert "This is a return flight" in user_msg


@pytest.mark.asyncio
async def test_parse_lifts_pricing_into_segment_details() -> None:
    """When Haiku populates `details.total_price` + `details.price_currency`
    (per the prompt rules), those flow through SegmentDraft validation
    unchanged and downstream auto-Expense creation sees them. This is the
    LLM-side mirror of the JSON-LD parser's _extract_price helper.

    The system prompt instructs Haiku to use the same key names + shapes
    the JSON-LD parser produces, so the auto-Expense flow in routes/inbox.py
    fires identically regardless of which strategy populated details.
    """
    client = MagicMock(spec=LLMClient)
    client.call = AsyncMock(
        return_value=_fake_response(
            tool_input={
                "segments": [
                    {
                        "type": "flight",
                        "status": "confirmed",
                        "start_at": "2026-06-04T16:55:00+02:00",
                        "start_tz": "Europe/Paris",
                        "confirmation_number": "XM8SK3",
                        "provider": "Air France",
                        "details": {
                            "flight_number": "AF7666",
                            "total_price": 351.76,
                            "price_currency": "USD",
                            "booking_time": "2026-04-09T14:58:00-05:00",
                        },
                    }
                ],
                "confidence": 0.78,
            },
        )
    )
    outcome = await parse_with_llm(client, _msg(), hint=None)
    assert len(outcome.result.segments) == 1
    seg = outcome.result.segments[0]
    assert seg.details["total_price"] == 351.76
    assert seg.details["price_currency"] == "USD"
    assert seg.details["booking_time"] == "2026-04-09T14:58:00-05:00"


@pytest.mark.asyncio
async def test_parse_no_tool_use_returns_empty() -> None:
    """Model that doesn't invoke the tool returns an empty result with a warning."""
    client = MagicMock(spec=LLMClient)
    response = MagicMock()
    response.content = [MagicMock(type="text")]  # not tool_use
    response.usage = MagicMock(
        input_tokens=50,
        output_tokens=10,
        cache_creation_input_tokens=None,
        cache_read_input_tokens=None,
    )
    client.call = AsyncMock(return_value=response)
    outcome = await parse_with_llm(client, _msg(), hint=None)
    assert outcome.result.segments == []
    assert outcome.result.confidence == 0.0
    assert outcome.result.warnings  # has at least one warning
    assert outcome.input_tokens == 50
    assert outcome.output_tokens == 10


@pytest.mark.asyncio
async def test_input_tokens_include_cached_prompt() -> None:
    """`usage.input_tokens` leaves out cached tokens; the budget needs the whole prompt."""
    client = MagicMock(spec=LLMClient)
    client.call = AsyncMock(
        return_value=_fake_response(
            tool_input={"segments": [], "confidence": 0.9},
            input_tokens=100,
            cache_creation_input_tokens=1500,
            cache_read_input_tokens=20,
        )
    )
    outcome = await parse_with_llm(client, _msg(), hint=None)
    assert outcome.input_tokens == 1620


@pytest.mark.asyncio
async def test_refusal_returns_empty_and_logs(caplog: pytest.LogCaptureFixture) -> None:
    """A safety refusal is an HTTP 200; its content must not be read as a parse."""
    client = MagicMock(spec=LLMClient)
    response = _fake_response(tool_input={"segments": [], "confidence": 0.9})
    response.stop_reason = "refusal"
    response.stop_details = MagicMock(category="general_harms")
    client.call = AsyncMock(return_value=response)
    outcome = await parse_with_llm(client, _msg(), hint=None)
    assert outcome.result.segments == []
    assert outcome.result.confidence == 0.0
    assert outcome.result.warnings == ["model refused (general_harms)"]
    assert "general_harms" in caplog.text
    assert outcome.input_tokens == 100


@pytest.mark.asyncio
async def test_call_request_shape() -> None:
    """Haiku 5.5 rejects sampling params; the extraction tool stays forced."""
    settings = MagicMock(llm_model="claude-haiku-5-5")
    settings.anthropic_api_key.get_secret_value.return_value = "sk-ant-test"
    client = LLMClient(settings)
    client._client = MagicMock()
    client._client.messages.create = AsyncMock()
    await client.call(user_content="hi")
    kwargs = client._client.messages.create.call_args.kwargs
    assert kwargs["model"] == "claude-haiku-5-5"
    assert kwargs["tool_choice"] == {"type": "tool", "name": "extract_segments"}
    # Haiku 4.5 rejects `effort`; leaving it out keeps LLM_MODEL usable for a rollback.
    assert "output_config" not in kwargs
    assert not {"temperature", "top_p", "top_k", "fallbacks"} & kwargs.keys()


def test_tool_schema_names_the_location_keys_the_app_reads() -> None:
    """Undescribed, Haiku 5.5 returns {"airport": "JFK"} and the location is lost."""
    segment = EXTRACT_SEGMENTS_TOOL["input_schema"]["properties"]["segments"]["items"]
    for side in ("start_location", "end_location"):
        keys = segment["properties"][side]["properties"].keys()
        assert {"iata", "city", "country", "name", "address"} <= keys


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "tool_input",
    [
        {"segments": [{"type": "flight"}], "confidence": 0.8},  # required fields missing
        {"segments": [], "confidence": None},
    ],
)
async def test_malformed_output_still_reports_tokens(tool_input: dict) -> None:
    """The call was billed even though its output is unusable."""
    client = MagicMock(spec=LLMClient)
    client.call = AsyncMock(return_value=_fake_response(tool_input=tool_input))
    outcome = await parse_with_llm(client, _msg(), hint=None)
    assert outcome.result.segments == []
    assert outcome.result.confidence == 0.0
    assert outcome.result.warnings == ["model returned malformed segments"]
    assert (outcome.input_tokens, outcome.output_tokens) == (100, 50)
