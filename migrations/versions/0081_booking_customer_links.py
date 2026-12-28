"""Customer page links (PNR gap): a link an agency or staff member makes for one booking's read-only customer page.

Only the SHA-256 of the random token is stored. A link stops working when it is turned off (revoked_at) or expires (30 days
after the booking's last travel date). A booking has at most one link that isn't turned off.

Revision ID: 0081_booking_customer_links
Revises: 0075_customer_board
"""

import sqlalchemy as sa
from alembic import op

revision = "0081_booking_customer_links"
down_revision = "0075_customer_board"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "booking_customer_links",
        sa.Column("id", sa.String(36), primary_key=True),
        sa.Column("booking_id", sa.String(36), sa.ForeignKey("bookings.id", ondelete="CASCADE"), nullable=False),
        sa.Column("token_hash", sa.String(64), nullable=False, unique=True),
        sa.Column("created_by_user_id", sa.Text(), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("revoked_at", sa.DateTime(timezone=True), nullable=True),
    )
    op.create_index("ix_booking_customer_links_booking", "booking_customer_links", ["booking_id"])
    op.create_index("uq_booking_customer_links_on", "booking_customer_links", ["booking_id"], unique=True,
                    postgresql_where=sa.text("revoked_at IS NULL"))


def downgrade() -> None:
    op.drop_index("uq_booking_customer_links_on", table_name="booking_customer_links")
    op.drop_index("ix_booking_customer_links_booking", table_name="booking_customer_links")
    op.drop_table("booking_customer_links")
