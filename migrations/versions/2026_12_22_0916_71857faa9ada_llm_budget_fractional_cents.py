"""llm_budget fractional cents

A typical Haiku call costs well under a cent, so whole cents overstated spend.

Revision ID: 71857faa9ada
Revises: 4cf28c429f18
Create Date: 2026-12-22 09:16:57.529147

"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

# revision identifiers, used by Alembic.
revision: str = "71857faa9ada"
down_revision: str | Sequence[str] | None = "4cf28c429f18"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    """Upgrade schema."""
    op.alter_column(
        "llm_budget",
        "cost_cents",
        existing_type=sa.Integer(),
        type_=sa.Numeric(14, 6),
        existing_nullable=False,
        existing_server_default="0",
    )


def downgrade() -> None:
    """Downgrade schema. Rounds up, as the integer column always did."""
    op.alter_column(
        "llm_budget",
        "cost_cents",
        existing_type=sa.Numeric(14, 6),
        type_=sa.Integer(),
        existing_nullable=False,
        existing_server_default="0",
        postgresql_using="ceil(cost_cents)::integer",
    )
