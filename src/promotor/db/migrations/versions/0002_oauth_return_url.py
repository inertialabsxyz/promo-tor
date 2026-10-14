"""The return address of an OAuth round trip (architecture §4, §13; inertialabsxyz/promo-tor#61).

Revision ID: 0002
Revises: 0001
Create Date: 2026-10-14 12:00:00.000000
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0002"
down_revision: str | None = "0001"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column("oauth_states", sa.Column("return_url", sa.Text(), nullable=True))


def downgrade() -> None:
    op.drop_column("oauth_states", "return_url")
