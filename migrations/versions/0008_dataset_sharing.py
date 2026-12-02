"""Add read-only dataset sharing and related audit targets.

Revision ID: 0008_dataset_sharing
Revises: 0007_admin_mfa
"""

from typing import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0008_dataset_sharing"
down_revision: str | None = "0007_admin_mfa"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column(
        "audit_events",
        sa.Column("related_target_type", sa.String(length=64), nullable=True),
    )
    op.add_column(
        "audit_events",
        sa.Column("related_target_id", sa.Integer(), nullable=True),
    )
    op.create_table(
        "dataset_shares",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column(
            "dataset_id",
            sa.Integer(),
            sa.ForeignKey("datasets.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column(
            "recipient_id",
            sa.Integer(),
            sa.ForeignKey("users.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.func.now(),
            nullable=False,
        ),
        sa.UniqueConstraint(
            "dataset_id",
            "recipient_id",
            name="uq_dataset_shares_dataset_recipient",
        ),
    )
    op.create_index(
        "ix_dataset_shares_recipient_id",
        "dataset_shares",
        ["recipient_id"],
    )


def downgrade() -> None:
    op.drop_index("ix_dataset_shares_recipient_id", table_name="dataset_shares")
    op.drop_table("dataset_shares")
    op.drop_column("audit_events", "related_target_id")
    op.drop_column("audit_events", "related_target_type")
