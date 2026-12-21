"""WebhookReplay: 24h replay-protection cache for ingest webhook."""

from __future__ import annotations

from datetime import datetime

from sqlalchemy import BigInteger, DateTime, Index, String
from sqlalchemy.orm import Mapped, mapped_column

from trip_tracker.models.base import Base


class WebhookReplay(Base):
    __tablename__ = "webhook_replay_cache"
    # The composite PK covers (ts_seconds, nonce) lookups; this index only
    # makes the prune query fast.
    __table_args__ = (Index("ix_webhook_replay_cache_expires_at", "expires_at"),)

    ts_seconds: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    nonce: Mapped[str] = mapped_column(String(64), primary_key=True)
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
