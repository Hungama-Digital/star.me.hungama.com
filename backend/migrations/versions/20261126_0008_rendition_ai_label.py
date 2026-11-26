"""Record whether a QC rendition carries the burned-in AI label.

Product (24/11/2026): no "Made with StarME AI" label, no Sign off. Renditions
made before the label existed stay false, so they cannot be signed off as-is.

Revision ID: 20261126_0008
Revises: 20261119_0007
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision: str = "20261126_0008"
down_revision: str | None = "20261119_0007"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column(
        "qc_renditions",
        sa.Column("ai_label", sa.Boolean(), nullable=False, server_default=sa.false()),
    )


def downgrade() -> None:
    op.drop_column("qc_renditions", "ai_label")
