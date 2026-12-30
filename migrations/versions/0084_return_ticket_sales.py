"""Return tickets on Ticket Sale Entry (travelian#565): the way back, for Travelian's and agencies' own sales.

Additive and nullable: an entry without a return date is One-way, as every existing one.
"""

import sqlalchemy as sa
from alembic import op

revision = "0084_return_ticket_sales"
down_revision = "0083_cash_receipts"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("ticket_sale_entries", sa.Column("return_date", sa.Date, nullable=True))
    op.add_column("ticket_sale_entries", sa.Column("return_flight_number", sa.String(12), nullable=True))
    op.add_column("ticket_sale_entries", sa.Column("return_departure_at", sa.DateTime(timezone=True), nullable=True))
    op.add_column("agency_books_sales", sa.Column("return_date", sa.Date, nullable=True))


def downgrade() -> None:
    op.drop_column("agency_books_sales", "return_date")
    op.drop_column("ticket_sale_entries", "return_departure_at")
    op.drop_column("ticket_sale_entries", "return_flight_number")
    op.drop_column("ticket_sale_entries", "return_date")
