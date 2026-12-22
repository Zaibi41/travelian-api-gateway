"""Agency back office (travelian#443): each agency's own books, completely apart from Travelian's.

- agency_books_accounts: the agency's own cash and bank accounts.
- agency_books_sales: its Ticket Sale Entries (its own supplier name, sale price and cost).
- agency_books_entries: every movement of its money: a customer's payment on a sale, an expense, or money in / out.
- agency_books_access: which of the four Finance screens the owner lets a staff member use (no row: none).
- agency_books_uploads: expense receipt upload links, so only the signer's agency can attach the file.

Nothing here is read by Travelian's finance, dashboards or reports. Every row carries agency_id, and the composite
foreign keys stop an entry from pointing at another agency's account or sale. Amounts are integer paisa.
"""

import sqlalchemy as sa
from alembic import op

revision = "0069_agency_books"
down_revision = "0068_fsd_ameer_e_millat"
branch_labels = None
depends_on = None

MAX = 100000000000


def _agency() -> sa.Column:
    return sa.Column("agency_id", sa.String(128), sa.ForeignKey("agencies.id", ondelete="RESTRICT"), nullable=False)


def _user(name: str = "created_by_user_id") -> sa.Column:
    return sa.Column(name, sa.String(36), sa.ForeignKey("users.id", ondelete="RESTRICT"), nullable=False)


def _at(name: str = "created_at") -> sa.Column:
    return sa.Column(name, sa.DateTime(timezone=True), nullable=False, server_default=sa.text("clock_timestamp()"))


def upgrade() -> None:
    op.create_table(
        "agency_books_accounts",
        sa.Column("id", sa.String(36), primary_key=True),
        _agency(),
        sa.Column("kind", sa.String(8), nullable=False),
        sa.Column("name", sa.String(120), nullable=False),
        sa.Column("opening_balance_minor", sa.BigInteger(), nullable=False, server_default="0"),
        sa.Column("active", sa.Boolean(), nullable=False, server_default=sa.true()),
        _user(), _at(),
        sa.CheckConstraint("kind IN ('cash', 'bank')", name="ck_agency_books_accounts_kind"),
        sa.CheckConstraint(f"opening_balance_minor BETWEEN -{MAX} AND {MAX}", name="ck_agency_books_accounts_opening"),
        sa.UniqueConstraint("id", "agency_id", name="uq_agency_books_accounts_scope"),
    )
    op.create_index("uq_agency_books_accounts_name", "agency_books_accounts", ["agency_id", sa.text("lower(name)")], unique=True)
    op.create_table(
        "agency_books_sales",
        sa.Column("id", sa.String(36), primary_key=True),
        _agency(),
        sa.Column("number", sa.Integer(), nullable=False),
        sa.Column("sold_on", sa.Date(), nullable=False),
        sa.Column("passenger_name", sa.String(200), nullable=False),
        sa.Column("customer_person_id", sa.String(36), sa.ForeignKey("saved_people.id", ondelete="RESTRICT"), nullable=True),
        sa.Column("passengers", sa.SmallInteger(), nullable=False, server_default="1"),
        sa.Column("route", sa.String(200), nullable=True),
        sa.Column("airline", sa.String(120), nullable=True),
        sa.Column("pnr", sa.String(40), nullable=True),
        sa.Column("ticket_number", sa.String(120), nullable=True),
        sa.Column("travel_date", sa.Date(), nullable=True),
        sa.Column("supplier_name", sa.String(120), nullable=True),
        sa.Column("booking_reference", sa.String(64), nullable=True),
        sa.Column("sale_minor", sa.BigInteger(), nullable=False),
        sa.Column("cost_minor", sa.BigInteger(), nullable=True),
        sa.Column("note", sa.String(500), nullable=True),
        sa.Column("state", sa.String(8), nullable=False, server_default="active"),
        sa.Column("void_reason", sa.String(500), nullable=True),
        _user(), _at(), _at("updated_at"),
        sa.CheckConstraint(f"sale_minor > 0 AND sale_minor <= {MAX}", name="ck_agency_books_sales_sale"),
        sa.CheckConstraint(f"cost_minor IS NULL OR cost_minor BETWEEN 0 AND {MAX}", name="ck_agency_books_sales_cost"),
        sa.CheckConstraint("passengers BETWEEN 1 AND 100", name="ck_agency_books_sales_passengers"),
        sa.CheckConstraint("state IN ('active', 'voided')", name="ck_agency_books_sales_state"),
        sa.UniqueConstraint("id", "agency_id", name="uq_agency_books_sales_scope"),
        sa.UniqueConstraint("agency_id", "number", name="uq_agency_books_sales_number"),
    )
    op.create_index("ix_agency_books_sales_date", "agency_books_sales", ["agency_id", "sold_on"])
    op.create_index("uq_agency_books_sales_booking", "agency_books_sales", ["agency_id", "booking_reference"], unique=True,
                    postgresql_where=sa.text("state = 'active' AND booking_reference IS NOT NULL"))
    op.create_table(
        "agency_books_entries",
        sa.Column("id", sa.String(36), primary_key=True),
        _agency(),
        sa.Column("account_id", sa.String(36), nullable=False),
        sa.Column("sale_id", sa.String(36), nullable=True),
        sa.Column("kind", sa.String(16), nullable=False),
        sa.Column("amount_minor", sa.BigInteger(), nullable=False),
        sa.Column("entry_date", sa.Date(), nullable=False),
        sa.Column("category", sa.String(16), nullable=True),
        sa.Column("description", sa.String(500), nullable=True),
        sa.Column("receipt_key", sa.String(300), nullable=True),
        sa.Column("state", sa.String(8), nullable=False, server_default="active"),
        sa.Column("void_reason", sa.String(500), nullable=True),
        _user(), _at(), _at("updated_at"),
        sa.ForeignKeyConstraint(["account_id", "agency_id"], ["agency_books_accounts.id", "agency_books_accounts.agency_id"],
                                ondelete="RESTRICT", name="fk_agency_books_entries_account"),
        sa.ForeignKeyConstraint(["sale_id", "agency_id"], ["agency_books_sales.id", "agency_books_sales.agency_id"],
                                ondelete="RESTRICT", name="fk_agency_books_entries_sale"),
        sa.CheckConstraint(f"amount_minor > 0 AND amount_minor <= {MAX}", name="ck_agency_books_entries_amount"),
        sa.CheckConstraint("kind IN ('sale_receipt', 'expense', 'money_in', 'money_out')", name="ck_agency_books_entries_kind"),
        sa.CheckConstraint("(kind = 'sale_receipt') = (sale_id IS NOT NULL)", name="ck_agency_books_entries_sale"),
        sa.CheckConstraint("(kind = 'expense') = (category IS NOT NULL)", name="ck_agency_books_entries_category"),
        sa.CheckConstraint("state IN ('active', 'voided')", name="ck_agency_books_entries_state"),
    )
    op.create_index("ix_agency_books_entries_date", "agency_books_entries", ["agency_id", "entry_date"])
    op.create_index("ix_agency_books_entries_sale", "agency_books_entries", ["sale_id"])
    op.create_table(
        "agency_books_access",
        sa.Column("user_id", sa.String(36), sa.ForeignKey("users.id", ondelete="CASCADE"), primary_key=True),
        sa.Column("agency_id", sa.String(128), sa.ForeignKey("agencies.id", ondelete="RESTRICT"), primary_key=True),
        sa.Column("ticket_sales", sa.Boolean(), nullable=False, server_default=sa.false()),
        sa.Column("expenses", sa.Boolean(), nullable=False, server_default=sa.false()),
        sa.Column("accounts", sa.Boolean(), nullable=False, server_default=sa.false()),
        sa.Column("customer_dues", sa.Boolean(), nullable=False, server_default=sa.false()),
        _user("updated_by_user_id"), _at("updated_at"),
    )
    op.create_table(
        "agency_books_uploads",
        sa.Column("asset_key", sa.String(300), primary_key=True),
        _agency(), _user("user_id"), _at(),
        sa.Column("claimed_entry_id", sa.String(36), nullable=True),
    )


def downgrade() -> None:
    for table in ("agency_books_uploads", "agency_books_access", "agency_books_entries", "agency_books_sales", "agency_books_accounts"):
        op.drop_table(table)
