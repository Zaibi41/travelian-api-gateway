"""Agency deposits (frontend issue 381, phase 1: manual bank transfer).

- agency_deposits: an agency's "I paid Travelian" for a bank transfer, with the receipt file (private S3 key under
  payment-proof/deposits/), the active receiving account paid into, amount (integer paisa), payment date and reference.
  Status pending -> approved (Finance credits the agency wallet; wallet_entry_id links the entry, one deposit per entry) or
  rejected (with a reason). The submitted fields never change (trigger); status only moves forward, from pending. The
  person who submitted it can never be the one who approves it (check).
"""

import sqlalchemy as sa
from alembic import op

revision = "0062_agency_deposits"
down_revision = "0061_quotation_booking"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "agency_deposits",
        sa.Column("id", sa.String(36), primary_key=True),
        sa.Column("agency_id", sa.String(128), sa.ForeignKey("agencies.id", ondelete="RESTRICT"), nullable=False),
        sa.Column("submitted_by_user_id", sa.String(36), sa.ForeignKey("users.id", ondelete="RESTRICT"), nullable=False),
        sa.Column("account_id", sa.String(36), sa.ForeignKey("payment_accounts.id", ondelete="RESTRICT"), nullable=False),
        sa.Column("amount_minor", sa.BigInteger(), nullable=False),
        sa.Column("paid_on", sa.Date(), nullable=False),
        sa.Column("reference", sa.String(120), nullable=False),
        sa.Column("note", sa.String(500), nullable=True),
        sa.Column("receipt_key", sa.String(300), nullable=False, unique=True),
        sa.Column("receipt_type", sa.String(40), nullable=False),
        sa.Column("receipt_size", sa.Integer(), nullable=False),
        sa.Column("status", sa.String(16), nullable=False, server_default="pending"),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.text("clock_timestamp()")),
        sa.Column("reviewed_by_user_id", sa.String(36), sa.ForeignKey("users.id", ondelete="RESTRICT"), nullable=True),
        sa.Column("reviewed_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("rejection_reason", sa.String(500), nullable=True),
        sa.Column("wallet_entry_id", sa.String(36), sa.ForeignKey("agency_wallet_entries.id", ondelete="RESTRICT"), nullable=True, unique=True),
        sa.CheckConstraint("amount_minor > 0 AND amount_minor <= 100000000000", name="ck_agency_deposits_amount"),
        sa.CheckConstraint("status IN ('pending', 'approved', 'rejected')", name="ck_agency_deposits_status"),
        sa.CheckConstraint("receipt_type IN ('image/jpeg', 'image/png', 'image/webp', 'application/pdf')", name="ck_agency_deposits_type"),
        sa.CheckConstraint("receipt_size > 0 AND receipt_size <= 5242880", name="ck_agency_deposits_size"),
        sa.CheckConstraint("receipt_key LIKE 'payment-proof/deposits/%'", name="ck_agency_deposits_key"),
        sa.CheckConstraint("status <> 'approved' OR (wallet_entry_id IS NOT NULL AND reviewed_by_user_id IS NOT NULL AND reviewed_at IS NOT NULL)",
                           name="ck_agency_deposits_approved"),
        sa.CheckConstraint("status <> 'rejected' OR (rejection_reason IS NOT NULL AND reviewed_by_user_id IS NOT NULL AND reviewed_at IS NOT NULL)",
                           name="ck_agency_deposits_rejected"),
        sa.CheckConstraint("status = 'pending' OR reviewed_by_user_id <> submitted_by_user_id", name="ck_agency_deposits_reviewer"),
    )
    op.create_index("ix_agency_deposits_agency", "agency_deposits", ["agency_id", "created_at"])
    op.create_index("ix_agency_deposits_status", "agency_deposits", ["status", "created_at"])
    op.execute("""
        CREATE FUNCTION agency_deposits_guard() RETURNS trigger LANGUAGE plpgsql AS $$
        BEGIN
            IF TG_OP = 'DELETE' THEN
                RAISE EXCEPTION 'agency deposits are never deleted';
            END IF;
            IF NEW.id <> OLD.id OR NEW.agency_id <> OLD.agency_id OR NEW.submitted_by_user_id <> OLD.submitted_by_user_id
               OR NEW.account_id <> OLD.account_id OR NEW.amount_minor <> OLD.amount_minor OR NEW.paid_on <> OLD.paid_on
               OR NEW.reference <> OLD.reference OR NEW.note IS DISTINCT FROM OLD.note OR NEW.receipt_key <> OLD.receipt_key
               OR NEW.receipt_type <> OLD.receipt_type OR NEW.receipt_size <> OLD.receipt_size OR NEW.created_at <> OLD.created_at THEN
                RAISE EXCEPTION 'an agency deposit''s agency, account, amount, date, reference and receipt never change';
            END IF;
            IF OLD.status <> 'pending' OR NEW.status NOT IN ('approved', 'rejected') THEN
                RAISE EXCEPTION 'agency deposit status can''t go from % to %', OLD.status, NEW.status;
            END IF;
            RETURN NEW;
        END $$""")
    op.execute("CREATE TRIGGER agency_deposits_guard BEFORE UPDATE OR DELETE ON agency_deposits FOR EACH ROW EXECUTE FUNCTION agency_deposits_guard()")


def downgrade() -> None:
    op.execute("DROP TRIGGER IF EXISTS agency_deposits_guard ON agency_deposits")
    op.execute("DROP FUNCTION IF EXISTS agency_deposits_guard()")
    op.drop_index("ix_agency_deposits_status", table_name="agency_deposits")
    op.drop_index("ix_agency_deposits_agency", table_name="agency_deposits")
    op.drop_table("agency_deposits")
