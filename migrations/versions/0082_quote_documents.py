"""What the shared quotation and invoice design prints: a quotation number (Q-10001 onwards, given by the database), the tax
on a manual quotation, and the tagline and office address of an agency's (and Travelian's) letterhead."""

import sqlalchemy as sa
from alembic import op

revision = "0082_quote_documents"
down_revision = "0079_manual_quotations"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("CREATE SEQUENCE quotation_numbers START WITH 10001")
    op.add_column("quotations", sa.Column("number", sa.BigInteger(), nullable=True))
    # Existing quotations are numbered in the order they were made.
    op.execute("UPDATE quotations q SET number = n.number FROM (SELECT id, 10000 + row_number() OVER (ORDER BY created_at, id) AS number"
               " FROM quotations) n WHERE q.id = n.id")
    op.execute("SELECT setval('quotation_numbers', COALESCE((SELECT max(number) FROM quotations), 10001),"
               " (SELECT count(*) > 0 FROM quotations))")
    op.alter_column("quotations", "number", server_default=sa.text("nextval('quotation_numbers')"), nullable=False)
    op.create_unique_constraint("uq_quotations_number", "quotations", ["number"])
    op.add_column("quotations", sa.Column("tax_minor", sa.BigInteger(), nullable=False, server_default="0"))
    op.create_check_constraint("ck_quotations_tax", "quotations", "tax_minor >= 0")
    op.add_column("agencies", sa.Column("tagline", sa.String(100), nullable=True))
    op.add_column("agencies", sa.Column("office_address", sa.String(200), nullable=True))


    op.add_column("site_contact", sa.Column("tagline", sa.String(100), nullable=True))
    op.add_column("site_contact", sa.Column("office_address", sa.String(200), nullable=True))


def downgrade() -> None:
    op.drop_column("site_contact", "office_address")
    op.drop_column("site_contact", "tagline")
    op.drop_column("agencies", "office_address")
    op.drop_column("agencies", "tagline")
    op.drop_constraint("ck_quotations_tax", "quotations", type_="check")
    op.drop_column("quotations", "tax_minor")
    op.drop_constraint("uq_quotations_number", "quotations", type_="unique")
    op.drop_column("quotations", "number")
    op.execute("DROP SEQUENCE quotation_numbers")
