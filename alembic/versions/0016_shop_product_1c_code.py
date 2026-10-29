"""shop products: 1C code and stock quantity for Excel import

Revision ID: 0016
Revises: 0015
Create Date: 2026-10-29 00:00:00.000000

"""

from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

revision: str = "0016"
down_revision: Union[str, None] = "0015"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.add_column("shop_products", sa.Column("external_code", sa.String(length=60), nullable=True))
    op.add_column("shop_products", sa.Column("stock_qty", sa.Integer(), nullable=True))
    op.create_index("ix_shop_products_external_code", "shop_products", ["external_code"])


def downgrade() -> None:
    op.drop_index("ix_shop_products_external_code", table_name="shop_products")
    op.drop_column("shop_products", "stock_qty")
    op.drop_column("shop_products", "external_code")
