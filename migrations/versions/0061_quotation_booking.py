"""Quotation to booking: the booking a quotation became.

quotations.booking_id is set once, when a booking made from the quotation is recorded (POST /v1/quotations/{id}/booking);
that is also what makes a quotation Accepted. A booking can belong to one quotation only (partial unique index).
"""

import sqlalchemy as sa
from alembic import op

revision = "0061_quotation_booking"
down_revision = "0060_quotations"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("quotations", sa.Column("booking_id", sa.String(36), sa.ForeignKey("bookings.id", ondelete="RESTRICT"), nullable=True))
    op.create_index("ux_quotations_booking", "quotations", ["booking_id"], unique=True, postgresql_where=sa.text("booking_id IS NOT NULL"))


def downgrade() -> None:
    op.drop_index("ux_quotations_booking", table_name="quotations")
    op.drop_column("quotations", "booking_id")
