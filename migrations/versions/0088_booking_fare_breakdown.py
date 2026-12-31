"""Fare breakdown stored at booking time (gateway#102, spec 19.7).

- bookings.fare_breakdown (JSONB, nullable): integer minor units in the booking's currency, written once when the booking is
  made: booked_minor, and, when the supplier or pricing gave them, searched_minor, base_fare_minor, discount_minor and the
  supplier's supplier_taxes_minor, supplier_fees_minor, supplier_service_charges_minor. A value that wasn't given is left out.
  NULL for bookings made before this migration.
"""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision = "0088_booking_fare_breakdown"
down_revision = "0087_ticket_issue_records"
branch_labels = None
depends_on = None


def upgrade():
    # Give up (and roll everything back, safe to run again) rather than queue behind a long request and stall all the others.
    op.execute("SET LOCAL lock_timeout = '10s'")
    op.add_column("bookings", sa.Column("fare_breakdown", postgresql.JSONB(), nullable=True))


def downgrade():
    op.drop_column("bookings", "fare_breakdown")
