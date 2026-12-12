"""Hotelbeds as a hotel supplier. Additive: its row in the suppliers list (as RateHawk's in 0038).

Hotelbeds bookings use the existing hotel tables: bookings.provider_id = 'hotelbeds', the rate key in
booking_hotel_stays.book_hash and Hotelbeds' booking reference in supplier_order_id.
"""

from alembic import op

revision = "0051_hotelbeds_supplier"
down_revision = "0050_hotel_booking"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("INSERT INTO suppliers (id, name, section, booking_mode, balance_mode) VALUES"
               " ('hotelbeds', 'Hotelbeds', 'hotels', 'api', 'manual') ON CONFLICT DO NOTHING")


def downgrade() -> None:
    op.execute("DELETE FROM suppliers s WHERE s.id = 'hotelbeds'"
               " AND NOT EXISTS (SELECT 1 FROM bookings b WHERE b.provider_id = 'hotelbeds')")
