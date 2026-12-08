"""Hotel booking through RateHawk (gateway#97). Additive.

- hotel_settings: one row, the USD -> PKR rate admins set in Settings (hotel rates arrive in USD until RateHawk's
  production key prices in PKR). Changes are audited (finance audit log).
- booking_hotel_stays: the stay of a hotel booking (product 'hotel'): hotel, dates, room, board, cancellation terms,
  guests per room (names only), the supplier's price and the rate used, and RateHawk's order reference.
  The supplier hashes and order IDs never leave the gateway; the voucher is fetched from RateHawk when asked.
"""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision = "0050_hotel_booking"
down_revision = "0049_hitit_pricing"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "hotel_settings",
        sa.Column("id", sa.SmallInteger(), primary_key=True),
        sa.Column("usd_to_pkr", sa.Numeric(12, 4), nullable=False),
        sa.Column("updated_by_user_id", sa.String(36), nullable=True),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.CheckConstraint("id = 1", name="ck_hotel_settings_one_row"),
        sa.CheckConstraint("usd_to_pkr > 0", name="ck_hotel_settings_rate"),
    )
    op.create_table(
        "booking_hotel_stays",
        sa.Column("booking_id", sa.String(36), sa.ForeignKey("bookings.id", ondelete="CASCADE"), primary_key=True),
        sa.Column("hotel_name", sa.String(255), nullable=False),
        sa.Column("address", sa.String(500), nullable=True),
        sa.Column("city", sa.String(120), nullable=True),
        sa.Column("country_code", sa.String(2), nullable=True),
        sa.Column("star_rating", sa.SmallInteger(), nullable=True),
        sa.Column("check_in", sa.Date(), nullable=False),
        sa.Column("check_out", sa.Date(), nullable=False),
        sa.Column("nights", sa.SmallInteger(), nullable=False),
        sa.Column("room_name", sa.String(255), nullable=False),
        sa.Column("board", sa.String(80), nullable=False),
        sa.Column("cancellation", sa.String(16), nullable=False),
        sa.Column("free_cancellation_until", sa.DateTime(timezone=True), nullable=True),
        sa.Column("rooms", postgresql.JSONB(), nullable=False),
        sa.Column("supplier_amount", sa.Numeric(14, 2), nullable=False),
        sa.Column("supplier_currency", sa.String(3), nullable=False),
        sa.Column("exchange_rate", sa.Numeric(12, 4), nullable=True),
        sa.Column("book_hash", sa.Text(), nullable=True),
        sa.Column("partner_order_id", sa.String(64), nullable=True, unique=True),
        sa.Column("supplier_order_id", sa.String(64), nullable=True),
        sa.Column("supplier_status", sa.String(32), nullable=True),
        sa.CheckConstraint("check_out > check_in", name="ck_hotel_stays_dates"),
        sa.CheckConstraint("cancellation IN ('free_until', 'non_refundable', 'charges_apply')", name="ck_hotel_stays_cancellation"),
    )


def downgrade() -> None:
    op.drop_table("booking_hotel_stays")
    op.drop_table("hotel_settings")
