"""refund payouts: track each refund through the gateway

Revision ID: 0004
Revises: 0003
Create Date: 2026-12-11
"""
import sqlalchemy as sa
from alembic import op

revision = "0004"
down_revision = "0003"
branch_labels = None
depends_on = None


def upgrade() -> None:
    with op.batch_alter_table("refunds") as batch_op:
        batch_op.add_column(sa.Column("note", sa.String(length=300), nullable=False, server_default=""))
        batch_op.add_column(sa.Column("provider_refund_id", sa.String(length=128), nullable=True))
        batch_op.add_column(sa.Column("requested_at", sa.DateTime(), nullable=True))
        batch_op.add_column(sa.Column("completed_at", sa.DateTime(), nullable=True))
        batch_op.add_column(sa.Column("log", sa.JSON(), nullable=False, server_default="[]"))
    with op.batch_alter_table("refunds") as batch_op:
        # The defaults only filled existing rows; the application sets these from now on.
        batch_op.alter_column("note", existing_type=sa.String(length=300), server_default=None)
        batch_op.alter_column("log", existing_type=sa.JSON(), server_default=None)
        batch_op.create_index(batch_op.f("ix_refunds_status"), ["status"])


def downgrade() -> None:
    with op.batch_alter_table("refunds") as batch_op:
        batch_op.drop_index(batch_op.f("ix_refunds_status"))
        for column in ("log", "completed_at", "requested_at", "provider_refund_id", "note"):
            batch_op.drop_column(column)
