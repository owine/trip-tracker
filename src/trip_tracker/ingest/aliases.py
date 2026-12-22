"""Resolve an email's recipient address to the user who owns it."""

from __future__ import annotations

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from trip_tracker.models.forwarding_alias import ForwardingAlias


async def find_alias(db: AsyncSession, to_address: str) -> ForwardingAlias | None:
    local_part = to_address.split("@", 1)[0].lower()
    return (
        await db.execute(select(ForwardingAlias).where(ForwardingAlias.local_part == local_part))
    ).scalar_one_or_none()
