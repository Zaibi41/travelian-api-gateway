"""Who pays reissue, void and penalty charges (travelian#495).

servicing_charges: one append-only row per charge, saying who pays it (Travelian, the agency from its wallet, or the
customer in Customer Dues). A booking's row points at its supplier_charges row; a Ticket Sale Entry's row is the charge
itself. Charges recorded before this migration have no row: Travelian bears them.

bank_supplier_id marks an entry's charge that Travelian transfers to the supplier's bank (no prepaid balance moves);
servicing_transfers records each such transfer and the account it left, append-only.

Revision ID: 0074_servicing_charges
Revises: 0072_supplier_charge_types
"""

import sqlalchemy as sa
from alembic import op

revision = "0074_servicing_charges"
down_revision = "0072_supplier_charge_types"
branch_labels = None
depends_on = None


def _fk(name: str, type_: sa.types.TypeEngine, target: str, **kwargs) -> sa.Column:
    return sa.Column(name, type_, sa.ForeignKey(target, ondelete="RESTRICT"), **kwargs)


def upgrade() -> None:
    bind = op.get_bind()
    offline = op.get_context().as_sql

    def like(table: str, column: str, default: sa.types.TypeEngine) -> sa.types.TypeEngine:
        if offline:
            return default
        return next(c["type"] for c in sa.inspect(bind).get_columns(table) if c["name"] == column)

    op.create_table(
        "servicing_charges",
        sa.Column("id", sa.String(36), primary_key=True),
        _fk("booking_id", like("bookings", "id", sa.String(36)), "bookings.id", nullable=True),
        _fk("ticket_sale_id", sa.String(36), "ticket_sale_entries.id", nullable=True),
        _fk("supplier_charge_id", like("supplier_charges", "id", sa.String(36)), "supplier_charges.id", nullable=True),
        sa.Column("charge_type", sa.String(8), nullable=False),
        sa.Column("amount_minor", sa.BigInteger(), nullable=False),
        sa.Column("payer", sa.String(10), nullable=False),
        sa.Column("passed_on_minor", sa.BigInteger(), nullable=False),
        _fk("agency_id", sa.String(128), "agencies.id", nullable=True),
        _fk("wallet_entry_id", sa.String(36), "agency_wallet_entries.id", nullable=True),
        _fk("supplier_id", like("suppliers", "id", sa.String(40)), "suppliers.id", nullable=True),
        _fk("bank_supplier_id", like("suppliers", "id", sa.String(40)), "suppliers.id", nullable=True),
        sa.Column("supplier_reference", sa.String(120), nullable=True),
        sa.Column("reason", sa.String(500), nullable=False),
        _fk("recorded_by_user_id", sa.String(36), "users.id", nullable=True),
        sa.Column("recorded_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.text("clock_timestamp()")),
        sa.CheckConstraint("(booking_id IS NULL) <> (ticket_sale_id IS NULL)", name="ck_servicing_charges_ticket"),
        sa.CheckConstraint("charge_type IN ('reissue', 'void', 'penalty')", name="ck_servicing_charges_type"),
        sa.CheckConstraint("amount_minor <> 0", name="ck_servicing_charges_amount"),
        sa.CheckConstraint("payer IN ('travelian', 'agency', 'customer') AND (payer = 'travelian') = (passed_on_minor = 0)",
                           name="ck_servicing_charges_payer"),
        sa.CheckConstraint("passed_on_minor = 0 OR (sign(passed_on_minor) = sign(amount_minor) AND abs(passed_on_minor) <= abs(amount_minor))",
                           name="ck_servicing_charges_passed_on"),
        sa.CheckConstraint("payer <> 'agency' OR (agency_id IS NOT NULL AND wallet_entry_id IS NOT NULL)", name="ck_servicing_charges_wallet"),
        sa.CheckConstraint("supplier_id IS NULL OR bank_supplier_id IS NULL", name="ck_servicing_charges_paid_from"),
    )
    op.create_index("ix_servicing_charges_booking", "servicing_charges", ["booking_id"])
    op.create_index("ix_servicing_charges_sale", "servicing_charges", ["ticket_sale_id"])
    op.create_index("ix_servicing_charges_supplier", "servicing_charges", ["supplier_id", "recorded_at"])
    op.execute("CREATE TRIGGER servicing_charges_append_only BEFORE UPDATE OR DELETE ON servicing_charges"
               " FOR EACH ROW EXECUTE FUNCTION finance_append_only()")
    op.create_table(
        "servicing_transfers",
        sa.Column("id", sa.String(36), primary_key=True),
        _fk("ticket_sale_id", sa.String(36), "ticket_sale_entries.id", nullable=False),
        _fk("supplier_id", like("suppliers", "id", sa.String(40)), "suppliers.id", nullable=False),
        sa.Column("amount_minor", sa.BigInteger(), nullable=False),
        _fk("payment_account_id", like("payment_accounts", "id", sa.String(36)), "payment_accounts.id", nullable=False),
        sa.Column("reference", sa.String(120), nullable=False),
        _fk("recorded_by_user_id", sa.String(36), "users.id", nullable=True),
        sa.Column("recorded_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.text("clock_timestamp()")),
        sa.CheckConstraint("amount_minor > 0", name="ck_servicing_transfers_amount"),
    )
    op.create_index("ix_servicing_transfers_sale", "servicing_transfers", ["ticket_sale_id"])
    op.create_index("ix_servicing_transfers_account", "servicing_transfers", ["payment_account_id"])
    op.execute("CREATE TRIGGER servicing_transfers_append_only BEFORE UPDATE OR DELETE ON servicing_transfers"
               " FOR EACH ROW EXECUTE FUNCTION finance_append_only()")


def downgrade() -> None:
    op.execute("DROP TRIGGER IF EXISTS servicing_transfers_append_only ON servicing_transfers")
    op.drop_table("servicing_transfers")
    op.execute("DROP TRIGGER IF EXISTS servicing_charges_append_only ON servicing_charges")
    op.drop_table("servicing_charges")
