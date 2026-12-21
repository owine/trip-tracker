"""Dismissed trip-merge suggestions, per-user, per-pair."""

from __future__ import annotations

import uuid
from datetime import datetime

from sqlalchemy import DateTime, ForeignKey, Index, func, text
from sqlalchemy.dialects.postgresql import UUID
from sqlalchemy.orm import Mapped, mapped_column

from trip_tracker.models.base import Base


class TripMergeDismissal(Base):
    __tablename__ = "trip_merge_dismissals"
    # The composite PK (user_id, trip_a_id, trip_b_id) is order-sensitive; this
    # expression index makes (A, B) and (B, A) the same pair.
    __table_args__ = (
        Index(
            "uq_trip_merge_dismissals_pair",
            "user_id",
            text("LEAST(trip_a_id, trip_b_id)"),
            text("GREATEST(trip_a_id, trip_b_id)"),
            unique=True,
        ),
    )

    user_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("users.id", ondelete="CASCADE"),
        primary_key=True,
    )
    trip_a_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("trips.id", ondelete="CASCADE"),
        primary_key=True,
    )
    trip_b_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("trips.id", ondelete="CASCADE"),
        primary_key=True,
    )
    dismissed_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        server_default=func.now(),
        nullable=False,
    )
