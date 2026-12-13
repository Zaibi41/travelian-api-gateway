"""Finance > Expenses (travelian#251): operating costs paid from a Travelian account.

- expenses: date, category, amount, the payment account it was paid from, note, who recorded it and an optional receipt
  (private S3 key). The account's balance on Accounts & Ledgers goes down by it. Super Admin can edit one (in place,
  audited) or void it with a reason; a voided expense no longer counts.
- expense_receipt_uploads: each receipt upload link the gateway signs, with the user it was signed for. Only that user can
  attach it, within a day, to one expense (as ticket_pdf_uploads).
Additive; no existing figure changes.
"""

import sqlalchemy as sa
from alembic import op

revision = "0055_expenses"
down_revision = "0054_supplier_failing_alert"
branch_labels = None
depends_on = None

CATEGORIES = ("salaries", "rent", "utilities", "software", "marketing", "legal", "other")


def upgrade() -> None:
    op.create_table(
        "expenses",
        sa.Column("id", sa.String(36), primary_key=True),
        sa.Column("number", sa.BigInteger(), sa.Identity(), nullable=False, unique=True),
        sa.Column("spent_on", sa.Date(), nullable=False),
        sa.Column("category", sa.String(20), nullable=False),
        sa.Column("amount_minor", sa.BigInteger(), nullable=False),
        sa.Column("payment_account_id", sa.String(36), sa.ForeignKey("payment_accounts.id", ondelete="RESTRICT"), nullable=False),
        sa.Column("note", sa.String(500), nullable=True),
        sa.Column("receipt_key", sa.String(300), nullable=True),
        sa.Column("recorded_by_user_id", sa.String(36), sa.ForeignKey("users.id", ondelete="RESTRICT"), nullable=True),
        sa.Column("recorded_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.text("clock_timestamp()")),
        sa.Column("state", sa.String(10), nullable=False, server_default="active"),
        sa.Column("voided_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("voided_by_user_id", sa.String(36), sa.ForeignKey("users.id", ondelete="RESTRICT"), nullable=True),
        sa.Column("void_reason", sa.String(500), nullable=True),
        sa.CheckConstraint("category IN (" + ", ".join(f"'{c}'" for c in CATEGORIES) + ")", name="ck_expenses_category"),
        sa.CheckConstraint("amount_minor > 0", name="ck_expenses_amount"),
        sa.CheckConstraint("state IN ('active', 'voided')", name="ck_expenses_state"),
    )
    op.create_index("ix_expenses_account", "expenses", ["payment_account_id"], postgresql_where=sa.text("state = 'active'"))
    op.create_index("ix_expenses_spent_on", "expenses", ["spent_on"])
    op.create_table(
        "expense_receipt_uploads",
        sa.Column("asset_key", sa.String(300), primary_key=True),
        sa.Column("user_id", sa.String(36), sa.ForeignKey("users.id", ondelete="RESTRICT"), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.text("clock_timestamp()")),
        sa.Column("claimed_expense_id", sa.String(36), sa.ForeignKey("expenses.id", ondelete="RESTRICT"), nullable=True),
    )


def downgrade() -> None:
    op.drop_table("expense_receipt_uploads")
    op.drop_index("ix_expenses_spent_on", table_name="expenses")
    op.drop_index("ix_expenses_account", table_name="expenses")
    op.drop_table("expenses")
