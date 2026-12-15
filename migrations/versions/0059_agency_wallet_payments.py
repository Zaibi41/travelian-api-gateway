"""Agencies pay held bookings from their wallet.

- agency_wallet_entries.kind gains 'booking_payment' (an amount below zero, reference = the booking reference). The wallet
  stays append-only and never below zero (checked in the same transaction as the payment).
- booking_payments.method gains 'wallet' (no receiving account: the money was already in the agency's wallet).
"""

import sqlalchemy as sa
from alembic import op

revision = "0059_agency_wallet_payments"
down_revision = "0058_agency_logo"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("ALTER TABLE agency_wallet_entries DISABLE TRIGGER agency_wallet_entries_append_only")
    op.alter_column("agency_wallet_entries", "kind", type_=sa.String(20), existing_type=sa.String(12), existing_nullable=False)
    op.execute("ALTER TABLE agency_wallet_entries ENABLE TRIGGER agency_wallet_entries_append_only")
    op.drop_constraint("ck_agency_wallet_kind", "agency_wallet_entries", type_="check")
    op.drop_constraint("ck_agency_wallet_amount", "agency_wallet_entries", type_="check")
    op.create_check_constraint("ck_agency_wallet_kind", "agency_wallet_entries", "kind IN ('deposit', 'adjustment', 'booking_payment')")
    op.create_check_constraint(
        "ck_agency_wallet_amount", "agency_wallet_entries",
        "(kind = 'deposit' AND amount_minor > 0) OR (kind = 'adjustment' AND amount_minor <> 0) OR (kind = 'booking_payment' AND amount_minor < 0)")
    op.drop_constraint("ck_booking_payments_method", "booking_payments", type_="check")
    op.create_check_constraint("ck_booking_payments_method", "booking_payments",
                               "method IN ('bank_transfer', 'jazzcash', '1link', 'payfast', 'alfalah', 'wallet')")


def downgrade() -> None:
    op.execute("DELETE FROM booking_payments WHERE method = 'wallet'")
    op.drop_constraint("ck_booking_payments_method", "booking_payments", type_="check")
    op.create_check_constraint("ck_booking_payments_method", "booking_payments",
                               "method IN ('bank_transfer', 'jazzcash', '1link', 'payfast', 'alfalah')")
    op.execute("ALTER TABLE agency_wallet_entries DISABLE TRIGGER agency_wallet_entries_append_only")
    op.execute("DELETE FROM agency_wallet_entries WHERE kind = 'booking_payment'")
    op.execute("ALTER TABLE agency_wallet_entries ENABLE TRIGGER agency_wallet_entries_append_only")
    op.drop_constraint("ck_agency_wallet_amount", "agency_wallet_entries", type_="check")
    op.drop_constraint("ck_agency_wallet_kind", "agency_wallet_entries", type_="check")
    op.create_check_constraint("ck_agency_wallet_kind", "agency_wallet_entries", "kind IN ('deposit', 'adjustment')")
    op.create_check_constraint("ck_agency_wallet_amount", "agency_wallet_entries",
                               "(kind = 'deposit' AND amount_minor > 0) OR (kind = 'adjustment' AND amount_minor <> 0)")
    op.alter_column("agency_wallet_entries", "kind", type_=sa.String(12), existing_type=sa.String(20), existing_nullable=False)
