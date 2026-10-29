"""bonuses for completed car wash bookings

Revision ID: 0011
Revises: 0010
Create Date: 2026-10-21 00:00:00.000000

"""

from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

revision: str = "0011"
down_revision: Union[str, None] = "0010"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    if op.get_bind().dialect.name == "postgresql":
        # Новое значение ENUM нельзя использовать в той же транзакции — добавляем отдельно
        with op.get_context().autocommit_block():
            op.execute("ALTER TYPE location_enum ADD VALUE IF NOT EXISTS 'wash'")
            op.execute("ALTER TYPE location_enum2 ADD VALUE IF NOT EXISTS 'wash'")
    op.add_column("wash_bookings", sa.Column("bonus_amount", sa.Numeric(12, 2), nullable=True))


def downgrade() -> None:
    # Значение ENUM в PostgreSQL удалить нельзя — оставляем, оно ни на что не влияет
    op.drop_column("wash_bookings", "bonus_amount")
