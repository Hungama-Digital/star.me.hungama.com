"""Artwork daily spot check (Product, 24/11/2026 answer 1).

Closed beta releases artwork without a gate; the QC lead checks every
artwork from the previous 24 hours by 12:00 IST and records who and when.

Revision ID: 20261126_0009
Revises: 20261126_0008
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision: str = "20261126_0009"
down_revision: str | None = "20261126_0008"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column(
        "artwork_swaps", sa.Column("spot_checked_at", sa.DateTime(timezone=True), nullable=True)
    )
    op.add_column("artwork_swaps", sa.Column("spot_checked_by", sa.String(255), nullable=True))


def downgrade() -> None:
    op.drop_column("artwork_swaps", "spot_checked_by")
    op.drop_column("artwork_swaps", "spot_checked_at")
