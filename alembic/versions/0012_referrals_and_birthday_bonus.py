"""refer-a-friend and birthday bonuses

Revision ID: 0012
Revises: 0011
Create Date: 2026-10-29 00:00:00.000000

"""

from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

revision: str = "0012"
down_revision: Union[str, None] = "0011"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    if op.get_bind().dialect.name == "postgresql":
        with op.get_context().autocommit_block():
            op.execute("ALTER TYPE location_enum ADD VALUE IF NOT EXISTS 'promo'")
            op.execute("ALTER TYPE location_enum2 ADD VALUE IF NOT EXISTS 'promo'")
    op.add_column("clients", sa.Column("referral_code", sa.String(length=12), nullable=True))
    op.add_column("clients", sa.Column("referred_by_id", sa.Integer(), sa.ForeignKey("clients.id"), nullable=True))
    op.add_column("clients", sa.Column("referral_rewarded_at", sa.DateTime(timezone=True), nullable=True))
    op.add_column("clients", sa.Column("birthday_bonus_year", sa.Integer(), nullable=True))
    op.add_column("clients", sa.Column("birth_date_changed_at", sa.DateTime(timezone=True), nullable=True))
    op.create_index("ix_clients_referral_code", "clients", ["referral_code"], unique=True)
    op.create_index("ix_clients_referred_by_id", "clients", ["referred_by_id"])


def downgrade() -> None:
    op.drop_index("ix_clients_referred_by_id", table_name="clients")
    op.drop_index("ix_clients_referral_code", table_name="clients")
    for column in ("birth_date_changed_at", "birthday_bonus_year", "referral_rewarded_at", "referred_by_id", "referral_code"):
        op.drop_column("clients", column)
