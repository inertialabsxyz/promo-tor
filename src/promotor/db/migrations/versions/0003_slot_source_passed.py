"""The `passed` slot source: a default slot that had passed when it was computed (architecture
§6, §10.1; inertialabsxyz/promo-tor#68).

Revision ID: 0003
Revises: 0002
Create Date: 2026-10-14 12:00:00.000000
"""

from collections.abc import Sequence

from alembic import op

revision: str = "0003"
down_revision: str | None = "0002"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

NAME = "ck_campaign_items_slot_source"


def upgrade() -> None:
    op.drop_constraint(op.f(NAME), "campaign_items", type_="check")
    op.create_check_constraint(
        op.f(NAME),
        "campaign_items",
        "slot_source IN ('default', 'override', 'on_approval', 'none', 'passed')",
    )


def downgrade() -> None:
    # A `passed` slot is a `default` slot with no time, as one with no event date is.
    op.execute("UPDATE campaign_items SET slot_source = 'default' WHERE slot_source = 'passed'")
    op.drop_constraint(op.f(NAME), "campaign_items", type_="check")
    op.create_check_constraint(
        op.f(NAME),
        "campaign_items",
        "slot_source IN ('default', 'override', 'on_approval', 'none')",
    )
