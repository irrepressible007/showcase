"""hold limits: a payment deadline and the buyer's network on each order

Revision ID: 0003
Revises: 0002
Create Date: 2026-12-11
"""
import sqlalchemy as sa
from alembic import op

revision = "0003"
down_revision = "0002"
branch_labels = None
depends_on = None


def upgrade() -> None:
    with op.batch_alter_table("orders") as batch_op:
        batch_op.add_column(sa.Column("pay_by", sa.DateTime(), nullable=True))
        batch_op.add_column(sa.Column("client_key", sa.String(length=64), nullable=False, server_default=""))
    # Orders placed before this change were held for the whole payment window from the start.
    op.execute("UPDATE orders SET pay_by = expires_at")
    with op.batch_alter_table("orders") as batch_op:
        batch_op.alter_column("pay_by", existing_type=sa.DateTime(), nullable=False)
        batch_op.alter_column("client_key", existing_type=sa.String(length=64), server_default=None)
        batch_op.create_index("ix_orders_event_client", ["event_id", "client_key"])


def downgrade() -> None:
    with op.batch_alter_table("orders") as batch_op:
        batch_op.drop_index("ix_orders_event_client")
        batch_op.drop_column("client_key")
        batch_op.drop_column("pay_by")
