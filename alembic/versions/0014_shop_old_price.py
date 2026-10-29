"""shop products: old (crossed-out) price for discounts

Revision ID: 0014
Revises: 0013
Create Date: 2026-10-29 00:00:00.000000

"""

from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

revision: str = "0014"
down_revision: Union[str, None] = "0013"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.add_column("shop_products", sa.Column("old_price", sa.Numeric(10, 2), nullable=True))


def downgrade() -> None:
    op.drop_column("shop_products", "old_price")
