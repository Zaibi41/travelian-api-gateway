"""Manual quotations: a quote typed in by hand (Umrah package or flight), beside the ones made from a search.

quotations.source says how a quotation was made: 'search' (a flight search), 'group' (a Group Ticketing fare) or 'manual';
existing rows get search or group. product is set on manual quotations ('umrah' or 'flight'); NULL means it is read from the
search, as before. price_lines holds label, count, cost_minor and price_minor per passenger or room type, package the Umrah
details (NULL for flights); refund_note and notes are the free text. All of these are NULL on search and group quotations.

Also for manual quotations: extra_lines (visa, transport and other priced lines), discount_minor, received_minor (only shown,
never posted to a ledger or wallet), the customer's phone and email, and the two ticks that print them (show_contact,
show_balance). quote_terms is the text printed at the foot of an agency's quotations (agencies) and of Travelian's
(quote_settings, one row).
"""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision = "0079_manual_quotations"
down_revision = "0081_booking_customer_links"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("quotations", sa.Column("source", sa.String(10), nullable=False, server_default="search"))
    op.execute("UPDATE quotations SET source = 'group' WHERE search_request->>'product' = 'group'")
    op.add_column("quotations", sa.Column("product", sa.String(10), nullable=True))
    op.add_column("quotations", sa.Column("price_lines", postgresql.JSONB(), nullable=True))
    op.add_column("quotations", sa.Column("package", postgresql.JSONB(), nullable=True))
    op.add_column("quotations", sa.Column("refund_note", sa.String(120), nullable=True))
    op.add_column("quotations", sa.Column("notes", sa.String(300), nullable=True))
    op.add_column("quotations", sa.Column("extra_lines", postgresql.JSONB(), nullable=True))
    op.add_column("quotations", sa.Column("discount_minor", sa.BigInteger(), nullable=False, server_default="0"))
    op.add_column("quotations", sa.Column("received_minor", sa.BigInteger(), nullable=False, server_default="0"))
    op.add_column("quotations", sa.Column("show_balance", sa.Boolean(), nullable=False, server_default=sa.false()))
    op.add_column("quotations", sa.Column("customer_phone", sa.String(30), nullable=True))
    op.add_column("quotations", sa.Column("customer_email", sa.String(120), nullable=True))
    op.add_column("quotations", sa.Column("show_contact", sa.Boolean(), nullable=False, server_default=sa.false()))
    op.add_column("agencies", sa.Column("quote_terms", sa.String(300), nullable=True))
    op.create_table("quote_settings", sa.Column("id", sa.Integer(), primary_key=True), sa.Column("quote_terms", sa.String(300), nullable=True),
                    sa.Column("updated_by_user_id", sa.Text(), nullable=True),
                    sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
                    sa.CheckConstraint("id = 1", name="ck_quote_settings_one_row"))
    op.create_check_constraint("ck_quotations_manual_amounts", "quotations", "discount_minor >= 0 AND received_minor >= 0")
    op.create_check_constraint("ck_quotations_source", "quotations", "source IN ('search', 'group', 'manual')")
    op.create_check_constraint("ck_quotations_product", "quotations", "product IN ('flight', 'umrah')")
    op.create_check_constraint("ck_quotations_manual_product", "quotations", "source <> 'manual' OR product IS NOT NULL")


def downgrade() -> None:
    op.drop_table("quote_settings")
    op.drop_column("agencies", "quote_terms")
    op.drop_constraint("ck_quotations_manual_amounts", "quotations", type_="check")
    for column in ("show_contact", "customer_email", "customer_phone", "show_balance", "received_minor", "discount_minor", "extra_lines"):
        op.drop_column("quotations", column)
    op.drop_constraint("ck_quotations_manual_product", "quotations", type_="check")
    op.drop_constraint("ck_quotations_product", "quotations", type_="check")
    op.drop_constraint("ck_quotations_source", "quotations", type_="check")
    for column in ("notes", "refund_note", "package", "price_lines", "product", "source"):
        op.drop_column("quotations", column)
