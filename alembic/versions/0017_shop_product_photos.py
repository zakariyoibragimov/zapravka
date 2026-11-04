"""shop products: several photos per product

Revision ID: 0017
Revises: 0016
Create Date: 2026-10-31 00:00:00.000000

"""

from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

revision: str = "0017"
down_revision: Union[str, None] = "0016"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.create_table(
        "shop_product_photos",
        sa.Column("id", sa.Integer(), primary_key=True, autoincrement=True),
        sa.Column("product_id", sa.Integer(), sa.ForeignKey("shop_products.id", ondelete="CASCADE"), nullable=False),
        sa.Column("filename", sa.String(length=80), nullable=False),
    )
    op.create_index("ix_shop_product_photos_product_id", "shop_product_photos", ["product_id"])


def downgrade() -> None:
    op.drop_index("ix_shop_product_photos_product_id", table_name="shop_product_photos")
    op.drop_table("shop_product_photos")
