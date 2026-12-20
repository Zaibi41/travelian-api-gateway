"""The "Travelian Test" provider's data (travelian#380). Additive.

- bookings.is_test_provider: the flag on a test booking, worked out by the database from provider_id so it can't drift.
  (bookings.is_test is something else: staff's "Do not issue" mark.)
- test_ledger_entries: the payments and refunds of test bookings, apart from every real money table.
- Triggers: the real money tables refuse a row for a test booking.
The gateway runs without this migration: the test provider is then not set up and no test booking can exist.
"""

import sqlalchemy as sa
from alembic import op

revision = "0067_test_provider"
down_revision = "0066_agency_pricing_rules"
branch_labels = None
depends_on = None

#: Real money tables that name their booking by booking_id.
MONEY_TABLES = ("booking_payments", "refunds", "supplier_charges", "supplier_refunds", "booking_payment_shortfalls",
                "booking_supplier_billing", "payment_slips", "payfast_attempts", "journals", "ledger_gaps")


def upgrade() -> None:
    op.add_column("bookings", sa.Column("is_test_provider", sa.Boolean(),
                                        sa.Computed("coalesce(provider_id = 'travelian_test', false)", persisted=True)))
    op.create_table(
        "test_ledger_entries",
        sa.Column("id", sa.String(36), primary_key=True),
        sa.Column("booking_id", sa.String(36), sa.ForeignKey("bookings.id", ondelete="CASCADE"), nullable=False, index=True),
        sa.Column("kind", sa.String(10), nullable=False),
        sa.Column("amount_minor", sa.BigInteger(), nullable=False),
        sa.Column("currency", sa.String(3), nullable=False),
        sa.Column("method", sa.String(20), nullable=False),
        sa.Column("received_into", sa.String(200), nullable=True),
        sa.Column("reference", sa.String(80), nullable=True),
        sa.Column("reason", sa.Text(), nullable=True),
        sa.Column("status", sa.String(12), nullable=False),
        sa.Column("rejection_reason", sa.Text(), nullable=True),
        sa.Column("payout_reference", sa.String(120), nullable=True),
        sa.Column("received_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("recorded_by_user_id", sa.String(36), nullable=True),
        sa.Column("recorded_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.text("clock_timestamp()")),
        sa.Column("approved_by_user_id", sa.String(36), nullable=True),
        sa.Column("approved_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("paid_by_user_id", sa.String(36), nullable=True),
        sa.Column("paid_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("rejected_by_user_id", sa.String(36), nullable=True),
        sa.Column("rejected_at", sa.DateTime(timezone=True), nullable=True),
        sa.CheckConstraint("kind IN ('payment', 'refund')", name="ck_test_ledger_kind"),
        sa.CheckConstraint("amount_minor > 0", name="ck_test_ledger_amount"),
    )
    op.execute("""
        CREATE FUNCTION refuse_test_booking_money() RETURNS trigger LANGUAGE plpgsql AS $$
        BEGIN
          IF EXISTS (SELECT 1 FROM bookings WHERE id = NEW.booking_id AND provider_id = 'travelian_test') THEN
            RAISE EXCEPTION 'a test booking cannot enter %', TG_TABLE_NAME;
          END IF;
          RETURN NEW;
        END $$
    """)
    for table in MONEY_TABLES:
        op.execute(f"CREATE TRIGGER {table}_no_test BEFORE INSERT OR UPDATE ON {table}"
                   " FOR EACH ROW EXECUTE FUNCTION refuse_test_booking_money()")
    op.execute("""
        CREATE FUNCTION refuse_test_wallet_entry() RETURNS trigger LANGUAGE plpgsql AS $$
        BEGIN
          IF EXISTS (SELECT 1 FROM bookings WHERE provider_id = 'travelian_test'
                     AND reference IN (NEW.reference, substr(NEW.reference, 8))) THEN
            RAISE EXCEPTION 'a test booking cannot enter an agency wallet';
          END IF;
          RETURN NEW;
        END $$
    """)
    op.execute("CREATE TRIGGER agency_wallet_entries_no_test BEFORE INSERT ON agency_wallet_entries"
               " FOR EACH ROW EXECUTE FUNCTION refuse_test_wallet_entry()")


def downgrade() -> None:
    op.execute("DROP TRIGGER agency_wallet_entries_no_test ON agency_wallet_entries")
    op.execute("DROP FUNCTION refuse_test_wallet_entry()")
    for table in MONEY_TABLES:
        op.execute(f"DROP TRIGGER {table}_no_test ON {table}")
    op.execute("DROP FUNCTION refuse_test_booking_money()")
    op.drop_table("test_ledger_entries")
    op.drop_column("bookings", "is_test_provider")
