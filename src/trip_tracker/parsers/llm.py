"""Anthropic Haiku 5.5 strategy: tool-use forced structured output.

Two layers:
- LLMClient: thin wrapper over anthropic.AsyncAnthropic, async .call() method.
- parse_with_llm(client, msg, hint): orchestrates message construction, tool use,
  response decoding, confidence clamping. Returns LLMOutcome (ParseResult + token counts).

Budget enforcement happens in dispatch.py — this module assumes the call is
allowed.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from email.message import EmailMessage
from typing import Any

from anthropic import AsyncAnthropic

from trip_tracker.config import WorkerSettings
from trip_tracker.parsers._email_text import decode_text_payload
from trip_tracker.parsers.base import ParseResult, SegmentDraft
from trip_tracker.schemas.llm import EXTRACT_SEGMENTS_TOOL, SYSTEM_PROMPT

logger = logging.getLogger(__name__)

HAIKU_CONFIDENCE_CEILING = 0.85

# Stored as segments.parse_source.
# Older rows keep the label of the model that parsed them.
LLM_SOURCE = "llm:haiku-5-5"


class LLMClient:
    """Thin Anthropic wrapper. Single call() method to keep mocking trivial."""

    def __init__(self, settings: WorkerSettings) -> None:
        self._settings = settings
        self._client = AsyncAnthropic(api_key=settings.anthropic_api_key.get_secret_value())

    async def call(self, *, user_content: str) -> Any:
        """One Haiku call with prompt-caching enabled on the system prompt.

        The dict literals for `system`, `tools`, `tool_choice`, and `messages`
        are structurally what the SDK accepts, but mypy can't narrow the dict
        types into the SDK's TypedDicts (TextBlockParam, ToolChoiceToolParam,
        etc.). Constructing TypedDict instances at every call site would just
        be ceremony for the same wire shape. Suppress narrowly.
        """
        return await self._client.messages.create(  # type: ignore[call-overload]
            model=self._settings.llm_model,
            max_tokens=4096,
            system=[
                {
                    "type": "text",
                    "text": SYSTEM_PROMPT,
                    "cache_control": {"type": "ephemeral"},
                }
            ],
            tools=[EXTRACT_SEGMENTS_TOOL],
            tool_choice={"type": "tool", "name": "extract_segments"},
            messages=[{"role": "user", "content": user_content}],
        )


def _msg_to_text(msg: EmailMessage) -> str:
    parts = [
        f"Subject: {msg.get('Subject', '')}",
        f"From: {msg.get('From', '')}",
        f"To: {msg.get('To', '')}",
        f"Date: {msg.get('Date', '')}",
        "",
    ]
    if msg.is_multipart():
        for part in msg.walk():
            if part.get_content_type() == "text/plain":
                payload = part.get_payload(decode=True)
                if isinstance(payload, bytes):
                    parts.append(decode_text_payload(payload, part.get_content_charset()))
                break
    else:
        if msg.get_content_type().startswith("text/"):
            payload = msg.get_payload(decode=True)
            if isinstance(payload, bytes):
                parts.append(decode_text_payload(payload, msg.get_content_charset()))
    return "\n".join(parts)


@dataclass
class LLMOutcome:
    """ParseResult plus the token counts so callers can record exact LLM cost."""

    result: ParseResult
    input_tokens: int
    output_tokens: int


async def parse_with_llm(client: LLMClient, msg: EmailMessage, *, hint: str | None) -> LLMOutcome:
    """Run Haiku once, decode the tool-use response, return LLMOutcome.

    `hint` (optional): short user-supplied note appended to the user message
    (the "Re-ask Claude with hint" inbox action).

    Returns LLMOutcome — the worker uses input/output_tokens to call
    `cost_cents_for_usage` and `record_usage` (Task 16).
    """
    user_text = _msg_to_text(msg)
    if hint:
        user_text += f"\n\n[User hint: {hint}]"

    response = await client.call(user_content=user_text)

    # `input_tokens` leaves out cached tokens. Count the whole prompt: its length
    # picks the rate card, and pricing cached tokens at the full rate is off by
    # well under a cent.
    in_tok = sum(
        int(getattr(response.usage, field, 0) or 0)
        for field in ("input_tokens", "cache_creation_input_tokens", "cache_read_input_tokens")
    )
    out_tok = int(getattr(response.usage, "output_tokens", 0) or 0)

    if response.stop_reason == "refusal":
        category = getattr(response.stop_details, "category", None)
        logger.warning("llm refused to parse email: category=%s", category)
        return LLMOutcome(
            result=ParseResult(
                segments=[],
                confidence=0.0,
                source=LLM_SOURCE,
                warnings=[f"model refused ({category})"],
            ),
            input_tokens=in_tok,
            output_tokens=out_tok,
        )

    tool_input: dict[str, Any] | None = None
    for block in response.content:
        if getattr(block, "type", None) == "tool_use" and block.name == "extract_segments":
            tool_input = block.input
            break
    if tool_input is None:
        return LLMOutcome(
            result=ParseResult(
                segments=[],
                confidence=0.0,
                source=LLM_SOURCE,
                warnings=["model did not invoke extract_segments tool"],
            ),
            input_tokens=in_tok,
            output_tokens=out_tok,
        )

    try:
        raw_conf = float(tool_input.get("confidence", 0.0))
        result = ParseResult(
            segments=[SegmentDraft.model_validate(s) for s in tool_input.get("segments", [])],
            confidence=min(raw_conf, HAIKU_CONFIDENCE_CEILING),
            source=LLM_SOURCE,
        )
    except (TypeError, ValueError) as exc:  # pydantic's ValidationError is a ValueError
        # Return rather than raise, so the caller still records what the call cost.
        logger.warning("llm returned malformed segments: %s", exc)
        result = ParseResult(
            segments=[],
            confidence=0.0,
            source=LLM_SOURCE,
            warnings=["model returned malformed segments"],
        )

    return LLMOutcome(
        result=result,
        input_tokens=in_tok,
        output_tokens=out_tok,
    )
