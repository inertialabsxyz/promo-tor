"""The retry of a token refresh, and the hold on metrics that cannot be collected (architecture
§4, §13, §14.1; inertialabsxyz/promo-tor#63).

Revision ID: 0003
Revises: 0002
Create Date: 2026-10-14 15:00:00.000000
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0003"
down_revision: str | None = "0002"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column(
        "connections",
        sa.Column("refresh_failures", sa.Integer(), server_default="0", nullable=False),
    )
    op.add_column(
        "connections", sa.Column("refresh_retry_at", sa.DateTime(timezone=True), nullable=True)
    )
    op.create_table(
        "metric_holds",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("item_id", sa.Uuid(), nullable=False),
        sa.Column("channel", sa.Text(), nullable=True),
        sa.Column("failure_code", sa.Text(), nullable=True),
        sa.Column("held_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("retry_at", sa.DateTime(timezone=True), nullable=True),
        sa.CheckConstraint(
            "channel IS NULL OR channel IN ('email', 'x', 'instagram')",
            name=op.f("ck_metric_holds_channel"),
        ),
        sa.ForeignKeyConstraint(
            ["item_id"],
            ["campaign_items.id"],
            name=op.f("fk_metric_holds_item_id_campaign_items"),
            ondelete="CASCADE",
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_metric_holds")),
        sa.UniqueConstraint("item_id", name=op.f("uq_metric_holds_item_id")),
    )


def downgrade() -> None:
    op.drop_table("metric_holds")
    op.drop_column("connections", "refresh_retry_at")
    op.drop_column("connections", "refresh_failures")
