"""wash booking requests from the mobile app

Revision ID: 0009
Revises: 0008
Create Date: 2026-10-20 00:00:00.000000

"""

from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

revision: str = "0009"
down_revision: Union[str, None] = "0008"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.create_table(
        "wash_bookings",
        sa.Column("id", sa.Integer(), primary_key=True, autoincrement=True),
        sa.Column("client_id", sa.Integer(), sa.ForeignKey("clients.id"), nullable=False),
        sa.Column("service_id", sa.Integer(), sa.ForeignKey("wash_services.id", ondelete="SET NULL"), nullable=True),
        sa.Column("service_name", sa.String(length=120), nullable=False),
        sa.Column("price", sa.Numeric(10, 2), nullable=True),
        sa.Column("duration_minutes", sa.Integer(), nullable=False),
        sa.Column("desired_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("status", sa.String(length=20), nullable=False, server_default="pending"),
        sa.Column("comment", sa.String(length=300), nullable=True),
        sa.Column("staff_note", sa.String(length=300), nullable=True),
        sa.Column("handled_by", sa.String(length=200), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
    )
    op.create_index("ix_wash_bookings_client_id", "wash_bookings", ["client_id"])
    op.create_index("ix_wash_bookings_desired_at", "wash_bookings", ["desired_at"])
    op.create_index("ix_wash_bookings_status", "wash_bookings", ["status"])
    op.create_index("ix_wash_bookings_created_at", "wash_bookings", ["created_at"])


def downgrade() -> None:
    op.drop_table("wash_bookings")
