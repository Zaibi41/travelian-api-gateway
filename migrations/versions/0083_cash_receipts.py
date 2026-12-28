"""Cash for the amount received on a Ticket Sale Entry (travelian#546).

- payment_accounts.method may be 'cash': Travelian's own cash, never offered to customers. The row is created by the
  gateway the first time the Ticket Sale Entry form is opened.
- ticket_sale_entries.cash_note: the short note saved with a cash receipt (for example who gave it).

Additive: agencies' books (0069) already have cash accounts and a note on each receipt.
"""

import sqlalchemy as sa
from alembic import op

revision = "0083_cash_receipts"
down_revision = "0082_quote_documents"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.drop_constraint("ck_payment_accounts_method", "payment_accounts", type_="check")
    op.create_check_constraint("ck_payment_accounts_method", "payment_accounts", "method IN ('bank_transfer', 'jazzcash', '1link', 'cash')")
    op.add_column("ticket_sale_entries", sa.Column("cash_note", sa.String(200), nullable=True))


def downgrade() -> None:
    # Fails while a cash account exists: its receipts must not be silently lost.
    op.drop_column("ticket_sale_entries", "cash_note")
    op.drop_constraint("ck_payment_accounts_method", "payment_accounts", type_="check")
    op.create_check_constraint("ck_payment_accounts_method", "payment_accounts", "method IN ('bank_transfer', 'jazzcash', '1link')")
