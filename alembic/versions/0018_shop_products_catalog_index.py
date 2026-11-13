"""shop products: index for the public paginated catalog

Revision ID: 0018
Revises: 0017
Create Date: 2026-11-14 00:00:00.000000

"""

from typing import Sequence, Union

from alembic import op

revision: str = "0018"
down_revision: Union[str, None] = "0017"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.create_index("ix_shop_products_catalog", "shop_products", ["is_active", "sort_order", "id"])


def downgrade() -> None:
    op.drop_index("ix_shop_products_catalog", table_name="shop_products")
