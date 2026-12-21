"""dispatch_parse: each strategy raising, and the keep-best fall-through."""

from __future__ import annotations

import logging
from datetime import UTC, datetime
from email.message import EmailMessage
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from trip_tracker.parsers.base import ParseResult, SegmentDraft
from trip_tracker.parsers.dispatch import dispatch_parse
from trip_tracker.parsers.llm import LLMOutcome

_D = "trip_tracker.parsers.dispatch"


def _msg() -> EmailMessage:
    m = EmailMessage()
    m["From"] = "x@y.com"
    m.set_content("body")
    return m


def _draft() -> SegmentDraft:
    return SegmentDraft(type="flight", start_at=datetime(2026, 6, 1, tzinfo=UTC), start_tz="UTC")


def _result(confidence: float, source: str) -> ParseResult:
    return ParseResult(segments=[_draft()], confidence=confidence, source=source)


def _vendor(name: str, *, floor: float = 0.85, returns=None, raises=None) -> MagicMock:
    cls = MagicMock()
    cls.name = name
    cls.confidence_floor = floor
    if raises is not None:
        cls.return_value.parse.side_effect = raises
    else:
        cls.return_value.parse.return_value = returns
    return cls


async def _dispatch() -> object:
    return await dispatch_parse(_msg(), llm_client=MagicMock(), db=MagicMock(), cap_cents=100)


@pytest.mark.asyncio
async def test_jsonld_raising_is_logged_and_falls_through_to_vendor(caplog) -> None:
    vendor = _vendor("acme", returns=_result(0.9, "rules:acme"))
    with (
        patch(f"{_D}.parse_jsonld", side_effect=ValueError("bad microdata")),
        patch(f"{_D}.select_parsers", return_value=[vendor]),
        patch(f"{_D}.parse_with_llm") as llm,
        caplog.at_level(logging.WARNING, logger=_D),
    ):
        outcome = await _dispatch()

    assert outcome.result.source == "rules:acme"
    llm.assert_not_called()
    assert "jsonld dispatch error: bad microdata" in caplog.text


@pytest.mark.asyncio
async def test_vendor_raising_is_logged_and_next_vendor_tried(caplog) -> None:
    broken = _vendor("broken", raises=KeyError("missing"))
    working = _vendor("working", returns=_result(0.9, "rules:working"))
    with (
        patch(
            f"{_D}.parse_jsonld",
            return_value=ParseResult(segments=[], confidence=0.0, source="json-ld"),
        ),
        patch(f"{_D}.select_parsers", return_value=[broken, working]),
        patch(f"{_D}.parse_with_llm") as llm,
        caplog.at_level(logging.WARNING, logger=_D),
    ):
        outcome = await _dispatch()

    assert outcome.result.source == "rules:working"
    llm.assert_not_called()
    assert "vendor broken raised" in caplog.text


@pytest.mark.asyncio
async def test_llm_raising_is_logged_and_best_earlier_result_returned(caplog) -> None:
    weak_vendor = _vendor("weak", returns=_result(0.4, "rules:weak"))
    with (
        patch(
            f"{_D}.parse_jsonld",
            return_value=ParseResult(segments=[], confidence=0.0, source="json-ld"),
        ),
        patch(f"{_D}.select_parsers", return_value=[weak_vendor]),
        patch(f"{_D}.is_over_budget", new=AsyncMock(return_value=False)),
        patch(f"{_D}.parse_with_llm", new=AsyncMock(side_effect=RuntimeError("api down"))),
        caplog.at_level(logging.WARNING, logger=_D),
    ):
        outcome = await _dispatch()

    assert outcome.result.source == "rules:weak"
    assert outcome.budget_skipped is False
    assert (outcome.llm_input_tokens, outcome.llm_output_tokens) == (0, 0)
    assert "llm dispatch error: api down" in caplog.text


@pytest.mark.asyncio
async def test_all_strategies_raising_returns_empty_result() -> None:
    with (
        patch(f"{_D}.parse_jsonld", side_effect=ValueError("x")),
        patch(f"{_D}.select_parsers", return_value=[_vendor("v", raises=ValueError("y"))]),
        patch(f"{_D}.is_over_budget", new=AsyncMock(return_value=False)),
        patch(f"{_D}.parse_with_llm", new=AsyncMock(side_effect=ValueError("z"))),
    ):
        outcome = await _dispatch()

    assert outcome.result.segments == []
    assert outcome.result.confidence == 0.0


@pytest.mark.asyncio
async def test_weaker_later_results_do_not_replace_best() -> None:
    """Low JSON-LD (0.6) beats a weaker vendor (0.3) and a weaker LLM (0.5);
    LLM token counts are still reported because the call ran."""
    llm_outcome = LLMOutcome(result=_result(0.5, "llm:haiku"), input_tokens=7, output_tokens=3)
    with (
        patch(f"{_D}.parse_jsonld", return_value=_result(0.6, "json-ld")),
        patch(f"{_D}.select_parsers", return_value=[_vendor("v", returns=_result(0.3, "rules:v"))]),
        patch(f"{_D}.is_over_budget", new=AsyncMock(return_value=False)),
        patch(f"{_D}.parse_with_llm", new=AsyncMock(return_value=llm_outcome)),
    ):
        outcome = await _dispatch()

    assert outcome.result.source == "json-ld"
    assert (outcome.llm_input_tokens, outcome.llm_output_tokens) == (7, 3)
