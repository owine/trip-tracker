"""LlmBudget read/write helpers + Haiku 5.5 cost calculation."""

from __future__ import annotations

from datetime import UTC, datetime

from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession

from trip_tracker.models.llm_budget import LlmBudget

# Haiku 5.5 pricing in US cents per Mtok (input, output), per Anthropic docs.
# The length of the prompt picks the rate card for the whole request.
_LONG_PROMPT_TOKENS = 100_000
_HAIKU_CENTS_PER_MTOK = (10, 50)
_HAIKU_LONG_PROMPT_CENTS_PER_MTOK = (50, 250)


def cost_cents_for_usage(*, input_tokens: int, output_tokens: int) -> int:
    """Round-up cents cost for a Haiku call.

    Returns 0 only when both counts are 0; any nonzero usage rounds up to ≥1 cent.
    """
    if input_tokens == 0 and output_tokens == 0:
        return 0
    input_rate, output_rate = (
        _HAIKU_LONG_PROMPT_CENTS_PER_MTOK
        if input_tokens > _LONG_PROMPT_TOKENS
        else _HAIKU_CENTS_PER_MTOK
    )
    # Integer ceiling division: float math can round an exact cent up to the next.
    return -(-(input_tokens * input_rate + output_tokens * output_rate) // 1_000_000)


async def is_over_budget(db: AsyncSession, *, cap_cents: int) -> bool:
    today = datetime.now(tz=UTC).date()
    row = (
        await db.execute(select(LlmBudget.cost_cents).where(LlmBudget.day == today))
    ).scalar_one_or_none()
    return (row or 0) >= cap_cents


async def record_usage(db: AsyncSession, *, cost_cents: int) -> None:
    """Upsert today's row: cost_cents += delta, request_count += 1."""
    today = datetime.now(tz=UTC).date()
    stmt = (
        pg_insert(LlmBudget)
        .values(day=today, cost_cents=cost_cents, request_count=1)
        .on_conflict_do_update(
            index_elements=["day"],
            set_={
                "cost_cents": LlmBudget.cost_cents + cost_cents,
                "request_count": LlmBudget.request_count + 1,
            },
        )
    )
    await db.execute(stmt)
    await db.commit()
