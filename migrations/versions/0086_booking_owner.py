"""Booking owner (gateway#88): the back-office user working on a booking. Empty = unassigned.

Additive. Do not run automatically: the owner ships this migration by hand. Until it runs, the Bookings screens and the
Attention Queue show no owner and no Unassigned count, and assigning answers 503.
"""

import sqlalchemy as sa
from alembic import op

revision = "0086_booking_owner"
down_revision = "0085_sale_date_old_sale"
branch_labels = None
depends_on = None


def upgrade() -> None:
    # Give up (and roll everything back, safe to run again) rather than queue behind a long request and stall all the others.
    op.execute("SET LOCAL lock_timeout = '10s'")
    op.add_column("bookings", sa.Column("owner_user_id", sa.String(36),
                                        sa.ForeignKey("users.id", name="fk_bookings_owner_user", ondelete="SET NULL"), nullable=True))
    op.create_index("ix_bookings_owner_user_id", "bookings", ["owner_user_id"])


def downgrade() -> None:
    op.drop_index("ix_bookings_owner_user_id", table_name="bookings")
    op.drop_column("bookings", "owner_user_id")
