"""Source type on bookings (gateway#92, spec D5 and D8). Additive only.

- bookings.source_type: own_airline_id or supplier; NULL when not known (hotels, the test provider, Travelian's own group
  stock, a provider that is not in the suppliers list). Set by the database from the booking's provider (a flight: the
  supplier's section, direct = own airline ID; a group booking from a supplier: supplier), so every way a booking is saved
  records it. Existing bookings are filled in.
The issue also names an airline IDs table. It is not created: its columns are not specified and nothing uses it (own airline
IDs are already suppliers rows of the section "direct").

The gateway reads source_type without naming the column, so it runs before this migration too.
"""

import sqlalchemy as sa
from alembic import op

revision = "0090_source_type"
down_revision = "0089_saved_person_flags_notes"
branch_labels = None
depends_on = None

_DERIVED = """CASE WHEN {b}.product = 'group' THEN CASE WHEN {b}.provider_id IN ('travelian', 'travelian_test') THEN NULL ELSE 'supplier' END
    WHEN {b}.product = 'flight' THEN (SELECT CASE WHEN s.section = 'direct' THEN 'own_airline_id'
        WHEN s.section IN ('api', 'b2b', 'group') THEN 'supplier' END FROM suppliers s WHERE s.id = {b}.provider_id) END"""


def upgrade() -> None:
    # Give up (and roll everything back, safe to run again) rather than queue behind a long request and stall all the others.
    op.execute("SET LOCAL lock_timeout = '10s'")
    op.add_column("bookings", sa.Column("source_type", sa.String(20), nullable=True))
    op.create_check_constraint("ck_bookings_source_type", "bookings", "source_type IN ('own_airline_id', 'supplier')")
    op.execute(f"UPDATE bookings b SET source_type = {_DERIVED.format(b='b')}")
    op.execute(f"""CREATE FUNCTION set_booking_source_type() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
    IF (TG_OP = 'INSERT' AND NEW.source_type IS NULL) OR (TG_OP = 'UPDATE' AND NEW.provider_id IS DISTINCT FROM OLD.provider_id) THEN
        NEW.source_type := {_DERIVED.format(b='NEW')};
    END IF;
    RETURN NEW;
END $$""")
    op.execute("CREATE TRIGGER trg_bookings_source_type BEFORE INSERT OR UPDATE OF provider_id ON bookings"
               " FOR EACH ROW EXECUTE FUNCTION set_booking_source_type()")


def downgrade() -> None:
    op.execute("DROP TRIGGER trg_bookings_source_type ON bookings")
    op.execute("DROP FUNCTION set_booking_source_type()")
    op.drop_constraint("ck_bookings_source_type", "bookings", type_="check")
    op.drop_column("bookings", "source_type")
