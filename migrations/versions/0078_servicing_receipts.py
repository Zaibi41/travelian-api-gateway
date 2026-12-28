"""Customer payments of the fees on voided Ticket Sale Entries (travelian#495).

A voided entry can't be edited, so what its customer pays against the fees that stay charged is kept here, append-only,
with the account it was received into.

Revision ID: 0078_servicing_receipts
Revises: 0074_servicing_charges
"""

import sqlalchemy as sa
from alembic import op

revision = "0078_servicing_receipts"
down_revision = "0074_servicing_charges"
branch_labels = None
depends_on = None


def upgrade() -> None:
    bind = op.get_bind()
    offline = op.get_context().as_sql

    def like(table: str, column: str, default: sa.types.TypeEngine) -> sa.types.TypeEngine:
        if offline:
            return default
        return next(c["type"] for c in sa.inspect(bind).get_columns(table) if c["name"] == column)

    op.create_table(
        "servicing_receipts",
        sa.Column("id", sa.String(36), primary_key=True),
        sa.Column("ticket_sale_id", sa.String(36), sa.ForeignKey("ticket_sale_entries.id", ondelete="RESTRICT"), nullable=False),
        sa.Column("amount_minor", sa.BigInteger(), nullable=False),
        sa.Column("payment_account_id", like("payment_accounts", "id", sa.String(36)),
                  sa.ForeignKey("payment_accounts.id", ondelete="RESTRICT"), nullable=False),
        sa.Column("reference", sa.String(120), nullable=True),
        sa.Column("recorded_by_user_id", sa.String(36), sa.ForeignKey("users.id", ondelete="RESTRICT"), nullable=True),
        sa.Column("recorded_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.text("clock_timestamp()")),
        sa.CheckConstraint("amount_minor > 0", name="ck_servicing_receipts_amount"),
    )
    op.create_index("ix_servicing_receipts_sale", "servicing_receipts", ["ticket_sale_id"])
    op.create_index("ix_servicing_receipts_account", "servicing_receipts", ["payment_account_id"])
    op.execute("CREATE TRIGGER servicing_receipts_append_only BEFORE UPDATE OR DELETE ON servicing_receipts"
               " FOR EACH ROW EXECUTE FUNCTION finance_append_only()")


def downgrade() -> None:
    op.execute("DROP TRIGGER IF EXISTS servicing_receipts_append_only ON servicing_receipts")
    op.drop_table("servicing_receipts")
