"""PNR gaps: the ticketing time limit on a customer board card, and invoice numbers for invoices made from a PNR.

customer_board_cards: pnr, ticket_by (the ticketing time limit), ticket_remind_hours (how long before it the person who
added the card is emailed) and ticket_reminded_for (the limit a reminder was already sent for, so each is sent once).

pnr_invoice_numbers: the last invoice number given to each issuer (an agency's id, or 'travelian'). Only the counter is
kept: the invoice itself is not stored.

Revision ID: 0080_pnr_time_limit_invoice
Revises: 0081_booking_customer_links
"""

import sqlalchemy as sa
from alembic import op

revision = "0080_pnr_time_limit_invoice"
down_revision = "0081_booking_customer_links"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("customer_board_cards", sa.Column("pnr", sa.String(7), nullable=True))
    op.add_column("customer_board_cards", sa.Column("ticket_by", sa.DateTime(timezone=True), nullable=True))
    op.add_column("customer_board_cards", sa.Column("ticket_remind_hours", sa.SmallInteger(), nullable=True))
    op.add_column("customer_board_cards", sa.Column("ticket_reminded_for", sa.DateTime(timezone=True), nullable=True))
    op.create_index("ix_customer_board_ticket_by", "customer_board_cards", ["ticket_by"])
    op.create_table(
        "pnr_invoice_numbers",
        sa.Column("owner", sa.String(128), primary_key=True),
        sa.Column("last_number", sa.Integer(), nullable=False),
    )


def downgrade() -> None:
    op.drop_table("pnr_invoice_numbers")
    op.drop_index("ix_customer_board_ticket_by", table_name="customer_board_cards")
    op.drop_column("customer_board_cards", "ticket_reminded_for")
    op.drop_column("customer_board_cards", "ticket_remind_hours")
    op.drop_column("customer_board_cards", "ticket_by")
    op.drop_column("customer_board_cards", "pnr")
