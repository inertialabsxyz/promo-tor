"""The language of an organisation's public pages (architecture §4, §12; inertialabsxyz/promo-tor#58).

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
    # Each organisation that exists gets English: the language its pages have now.
    op.add_column(
        "organisations",
        sa.Column("locale", sa.Text(), server_default="en", nullable=False),
    )
    op.create_check_constraint(
        op.f("ck_organisations_locale"), "organisations", "locale IN ('en', 'es')"
    )


def downgrade() -> None:
    op.drop_constraint(op.f("ck_organisations_locale"), "organisations", type_="check")
    op.drop_column("organisations", "locale")
