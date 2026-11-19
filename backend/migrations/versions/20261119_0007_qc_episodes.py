"""QC per episode: episodes, kept renditions, saved decisions, test tagging.

Moves any order waiting in QC onto the new per-episode records (rendition 1,
request time = order creation) and tags orders and artwork from the accounts in
starme/test_accounts.txt as test. That tagging is the approved data migration
Requirement 18 of the 19/11/2026 QC review allows for.

Revision ID: 20261119_0007
Revises: 20261118_0006
"""

from __future__ import annotations

import uuid
from pathlib import Path

import sqlalchemy as sa
from alembic import op

revision: str = "20261119_0007"
down_revision: str | None = "20261118_0006"
branch_labels = None
depends_on = None

TEST_ACCOUNTS = Path(__file__).resolve().parents[2] / "starme" / "test_accounts.txt"


def upgrade() -> None:
    op.add_column(
        "orders", sa.Column("is_test", sa.Boolean(), nullable=False, server_default=sa.false())
    )
    op.add_column(
        "artwork_swaps",
        sa.Column("is_test", sa.Boolean(), nullable=False, server_default=sa.false()),
    )
    op.create_table(
        "qc_episodes",
        sa.Column("id", sa.String(36), primary_key=True),
        sa.Column(
            "order_id",
            sa.String(36),
            sa.ForeignKey("orders.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("episode_number", sa.Integer(), nullable=False),
        sa.Column("render_type", sa.String(30), nullable=False),
        sa.Column("request_time", sa.DateTime(timezone=True), nullable=False),
        sa.Column("status", sa.String(20), nullable=False),
        sa.Column("rendition", sa.Integer(), nullable=False),
        sa.Column("entered_review_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("claimed_by", sa.String(255), nullable=True),
        sa.Column("claimed_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("last_activity_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("decided_at", sa.DateTime(timezone=True), nullable=True),
        sa.UniqueConstraint("order_id", "episode_number"),
    )
    op.create_index("ix_qc_episodes_order_id", "qc_episodes", ["order_id"])
    op.create_index("ix_qc_episodes_status", "qc_episodes", ["status"])
    op.create_table(
        "qc_renditions",
        sa.Column("id", sa.String(36), primary_key=True),
        sa.Column(
            "qc_episode_id",
            sa.String(36),
            sa.ForeignKey("qc_episodes.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("number", sa.Integer(), nullable=False),
        sa.Column("object_key", sa.String(255), nullable=False),
        sa.Column("checksum_sha256", sa.String(64), nullable=False),
        sa.Column("entered_review_at", sa.DateTime(timezone=True), server_default=sa.func.now()),
        sa.UniqueConstraint("qc_episode_id", "number"),
    )
    op.create_index("ix_qc_renditions_qc_episode_id", "qc_renditions", ["qc_episode_id"])
    op.create_table(
        "qc_decisions",
        sa.Column("id", sa.String(36), primary_key=True),
        sa.Column(
            "qc_episode_id",
            sa.String(36),
            sa.ForeignKey("qc_episodes.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("rendition", sa.Integer(), nullable=False),
        sa.Column("decision", sa.String(20), nullable=False),
        sa.Column("reviewer", sa.String(255), nullable=False),
        sa.Column("checklist_json", sa.Text(), nullable=False),
        sa.Column("fix", sa.String(30), nullable=True),
        sa.Column("cancel_reason", sa.String(50), nullable=True),
        sa.Column("note", sa.Text(), nullable=False, server_default=""),
        sa.Column("pins_json", sa.Text(), nullable=False, server_default="[]"),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.func.now()),
    )
    op.create_index("ix_qc_decisions_qc_episode_id", "qc_decisions", ["qc_episode_id"])

    conn = op.get_bind()
    waiting = conn.execute(
        sa.text(
            "SELECT o.id, o.created_at, o.updated_at, e.episode_number, e.object_key, "
            "e.checksum_sha256 FROM orders o JOIN episode_outputs e ON e.order_id = o.id "
            "WHERE o.status = 'AWAITING_QC'"
        )
    ).all()
    for order_id, created, updated, number, key, checksum in waiting:
        episode_id = str(uuid.uuid4())
        conn.execute(
            sa.text(
                "INSERT INTO qc_episodes (id, order_id, episode_number, render_type, "
                "request_time, status, rendition, entered_review_at) VALUES "
                "(:id, :o, :n, 'FIRST_RENDER', :req, 'REVIEW', 1, :rev)"
            ),
            {"id": episode_id, "o": order_id, "n": number, "req": created, "rev": updated},
        )
        conn.execute(
            sa.text(
                "INSERT INTO qc_renditions (id, qc_episode_id, number, object_key, "
                "checksum_sha256, entered_review_at) VALUES (:id, :e, 1, :k, :c, :rev)"
            ),
            {"id": str(uuid.uuid4()), "e": episode_id, "k": key, "c": checksum, "rev": updated},
        )

    lines = TEST_ACCOUNTS.read_text().splitlines() if TEST_ACCOUNTS.is_file() else []
    refs = [line.strip() for line in lines if line.strip()[:1] not in ("", "#")]
    for table in ("orders", "artwork_swaps"):
        for ref in refs:
            conn.execute(
                sa.text(f"UPDATE {table} SET is_test = :t WHERE tester_reference = :r"),  # noqa: S608
                {"t": True, "r": ref},
            )


def downgrade() -> None:
    op.drop_table("qc_decisions")
    op.drop_table("qc_renditions")
    op.drop_table("qc_episodes")
    op.drop_column("artwork_swaps", "is_test")
    op.drop_column("orders", "is_test")
