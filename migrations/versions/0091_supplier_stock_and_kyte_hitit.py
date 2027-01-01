"""Owner's decisions after gateway#92: Travelian owns no inventory, and Kyte and Hitit are suppliers.

- suppliers: Kyte and Hitit (PIA) rows (section api, as South Air and Sooperfare), so they are on Supplier Balances, under
  Purchased from and in a booking's supplier payment list. No balance is set up, so nothing is deducted or refused until
  Finance records one. Search, pricing, markups and which providers are asked don't read this table.
- bookings.source_type: every group booking is "supplier" (Travelian's "owned" group stock too), and so is every Kyte and
  Hitit flight. Existing bookings are updated. The Travelian Test provider stays blank. The Owned/Supplier stock label on
  group screens is not read from this column and doesn't change.
"""

from alembic import op

revision = "0091_supplier_stock_kyte_hitit"
down_revision = "0090_source_type"
branch_labels = None
depends_on = None

_DERIVED = """CASE WHEN {b}.product = 'group' THEN CASE WHEN {b}.provider_id = 'travelian_test' THEN NULL ELSE 'supplier' END
    WHEN {b}.product = 'flight' THEN CASE WHEN {b}.provider_id IN ('kyte', 'hitit') THEN 'supplier'
        ELSE (SELECT CASE WHEN s.section = 'direct' THEN 'own_airline_id' WHEN s.section IN ('api', 'b2b', 'group') THEN 'supplier' END
              FROM suppliers s WHERE s.id = {b}.provider_id) END END"""

#: As 0090 set it, for the downgrade.
_BEFORE = """CASE WHEN {b}.product = 'group' THEN CASE WHEN {b}.provider_id IN ('travelian', 'travelian_test') THEN NULL ELSE 'supplier' END
    WHEN {b}.product = 'flight' THEN (SELECT CASE WHEN s.section = 'direct' THEN 'own_airline_id'
        WHEN s.section IN ('api', 'b2b', 'group') THEN 'supplier' END FROM suppliers s WHERE s.id = {b}.provider_id) END"""

#: The bookings either rule can differ on.
_AFFECTED = "(b.product = 'group' OR (b.product = 'flight' AND b.provider_id IN ('kyte', 'hitit')))"


def _function(derived: str) -> str:
    return f"""CREATE OR REPLACE FUNCTION set_booking_source_type() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
    IF (TG_OP = 'INSERT' AND NEW.source_type IS NULL) OR (TG_OP = 'UPDATE' AND NEW.provider_id IS DISTINCT FROM OLD.provider_id) THEN
        NEW.source_type := {derived.format(b='NEW')};
    END IF;
    RETURN NEW;
END $$"""


def _refill(derived: str) -> str:
    value = derived.format(b="b")
    return f"UPDATE bookings b SET source_type = {value} WHERE {_AFFECTED} AND b.source_type IS DISTINCT FROM ({value})"


def upgrade() -> None:
    # Give up (and roll everything back, safe to run again) rather than queue behind a long request and stall all the others.
    op.execute("SET LOCAL lock_timeout = '10s'")
    # A supplier Finance already added under the same name or id is left as it is.
    op.execute("INSERT INTO suppliers (id, name, section, booking_mode, balance_mode) VALUES"
               " ('kyte', 'Kyte', 'api', 'api', 'manual'), ('hitit', 'Hitit (PIA)', 'api', 'api', 'manual') ON CONFLICT DO NOTHING")
    op.execute(_function(_DERIVED))
    op.execute(_refill(_DERIVED))


def downgrade() -> None:
    op.execute("SET LOCAL lock_timeout = '10s'")
    # Only the rows this migration added, and only while no money record points at them.
    op.execute("DELETE FROM suppliers s WHERE s.id IN ('kyte', 'hitit') AND s.section = 'api' AND s.created_by_user_id IS NULL"
               " AND s.opening_set_at IS NULL"
               " AND NOT EXISTS (SELECT 1 FROM supplier_wallet_entries e WHERE e.provider_id = s.id)"
               " AND NOT EXISTS (SELECT 1 FROM supplier_charges c WHERE c.provider_id = s.id)"
               " AND NOT EXISTS (SELECT 1 FROM ticket_sale_entries t WHERE t.supplier_id = s.id)"
               " AND NOT EXISTS (SELECT 1 FROM booking_supplier_billing g WHERE g.supplier_id = s.id)"
               " AND NOT EXISTS (SELECT 1 FROM supplier_refunds r WHERE r.supplier_id = s.id)"
               " AND NOT EXISTS (SELECT 1 FROM servicing_charges v WHERE v.supplier_id = s.id OR v.bank_supplier_id = s.id)")
    op.execute(_function(_BEFORE))
    op.execute(_refill(_BEFORE))
