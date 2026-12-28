"""Manual quotations: a quote typed in by hand (Umrah package or flight), beside the ones made from a search.

quotations.source says how a quotation was made: 'search' (a flight search), 'group' (a Group Ticketing fare) or 'manual';
existing rows get search or group. product is set on manual quotations ('umrah' or 'flight'); NULL means it is read from the
search, as before. price_lines holds label, count, cost_minor and price_minor per passenger or room type, package the Umrah
details (NULL for flights); refund_note and notes are the free text. All of these are NULL on search and group quotations.
"""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision = "0079_manual_quotations"
down_revision = "0075_customer_board"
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
    op.create_check_constraint("ck_quotations_source", "quotations", "source IN ('search', 'group', 'manual')")
    op.create_check_constraint("ck_quotations_product", "quotations", "product IN ('flight', 'umrah')")
    op.create_check_constraint("ck_quotations_manual_product", "quotations", "source <> 'manual' OR product IS NOT NULL")


def downgrade() -> None:
    op.drop_constraint("ck_quotations_manual_product", "quotations", type_="check")
    op.drop_constraint("ck_quotations_product", "quotations", type_="check")
    op.drop_constraint("ck_quotations_source", "quotations", type_="check")
    for column in ("notes", "refund_note", "package", "price_lines", "product", "source"):
        op.drop_column("quotations", column)
