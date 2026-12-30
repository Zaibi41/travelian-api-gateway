"""Ticket Sale Entry, step 1 (travelian#583): Sale date, Old sale (record only) and passenger documents.

Additive. Do not run automatically: the owner ships this migration by hand.
- ticket_sale_entries.sale_date: the day the sale counts on in sales, reports, Customer Dues and the activity feed. Every
  existing entry gets the Pakistan day it is dated on today (Issued on, else Booked on, else the day it was entered), so
  nothing moves.
- ticket_sale_entries.old_sale: an old sale is recorded only; it changes no balance. Every existing entry is false.
- ticket_sale_passengers: optional document type, number, expiry and the saved person it came from.
"""

import sqlalchemy as sa
from alembic import op

revision = "0085_sale_date_old_sale"
down_revision = "0084_return_ticket_sales"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("ticket_sale_entries", sa.Column("sale_date", sa.Date, nullable=False, server_default=sa.text("CURRENT_DATE")))
    op.execute("UPDATE ticket_sale_entries SET sale_date = (COALESCE(issued_at, booked_at, submitted_at) AT TIME ZONE 'Asia/Karachi')::date")
    op.add_column("ticket_sale_entries", sa.Column("old_sale", sa.Boolean, nullable=False, server_default=sa.false()))
    op.add_column("ticket_sale_passengers", sa.Column("document_type", sa.String(8), nullable=True))
    op.add_column("ticket_sale_passengers", sa.Column("document_number", sa.String(40), nullable=True))
    op.add_column("ticket_sale_passengers", sa.Column("document_expiry", sa.Date, nullable=True))
    op.add_column("ticket_sale_passengers", sa.Column("saved_person_id", sa.String(36), nullable=True))


def downgrade() -> None:
    op.drop_column("ticket_sale_passengers", "saved_person_id")
    op.drop_column("ticket_sale_passengers", "document_expiry")
    op.drop_column("ticket_sale_passengers", "document_number")
    op.drop_column("ticket_sale_passengers", "document_type")
    op.drop_column("ticket_sale_entries", "old_sale")
    op.drop_column("ticket_sale_entries", "sale_date")
