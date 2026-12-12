"""Ticket Sale Entry: purchased from, how the supplier was paid, group ticket fields, several passengers (travelian#298).
Additive; no existing figure changes.

- suppliers.section gains 'group' (group ticket suppliers). The B2B partners and group suppliers named in the issue are
  added to the supplier list (new ones are added on Supplier Balances, no code change). A same-named supplier already on
  the list as a B2B portal becomes a group supplier.
- ticket_sale_entries.supplier_payment: how the supplier was paid: 'balance' (deducted from the airline ID's balance or the
  supplier wallet, as before), 'bank_transfer' (from a Travelian account, with the transaction reference) or 'unpaid'
  (owed to the supplier until marked paid). Every existing entry with an airline ID is 'balance', as it was.
- ticket_status gains 'awaiting_final_pnr' (group tickets until the supplier sends the final PNR). It moves money as
  'issued' does; recording the final PNR makes it 'issued'.
- Group ticket fields: airline, flight number, departure (date and time), final PNR, the ticket PDF (private S3 key).
- ticket_sale_passengers: one row per passenger (name, ticket number, cost, sale price). The entry's cost and sale price
  are their totals, worked out by the gateway. Every existing entry gets one passenger row from its own figures.
- ticket_pdf_uploads: each ticket PDF upload link the gateway signs, with the user it was signed for. A PDF can be
  attached only by that user, within a day, and to one entry (claimed_sale_id); nobody can attach a key they didn't
  upload themselves.
"""

import sqlalchemy as sa
from alembic import op

revision = "0053_ticket_sale_purchase"
down_revision = "0052_pricing_rule_percent"
branch_labels = None
depends_on = None

B2B = [("nct", "NCT"), ("sixsigma", "SixSigma")]
GROUP = [("skypass", "SkyPass"), ("al_haider", "Al Haider"), ("dhillon", "Dhillon"), ("sahi", "Sahi"), ("al_ayyan", "Al Ayyan"),
         ("travelnetwork", "Travel Network"), ("ameeremillat", "Ameer e Millat")]


def _add(supplier_id: str, name: str, section: str) -> None:
    op.execute(sa.text("INSERT INTO suppliers (id, name, section, booking_mode, balance_mode) SELECT :id, :n, :s, 'manual', 'manual'"
                       " WHERE NOT EXISTS (SELECT 1 FROM suppliers WHERE id = :id OR lower(name) = lower(:n))")
               .bindparams(id=supplier_id, n=name, s=section))


def upgrade() -> None:
    op.drop_constraint("ck_suppliers_section", "suppliers", type_="check")
    op.create_check_constraint("ck_suppliers_section", "suppliers", "section IN ('api', 'direct', 'b2b', 'group', 'hotels')")
    for supplier_id, name in B2B:
        _add(supplier_id, name, "b2b")
    for supplier_id, name in GROUP:
        op.execute(sa.text("UPDATE suppliers SET section = 'group' WHERE section = 'b2b' AND lower(name) = lower(:n)").bindparams(n=name))
        _add(supplier_id, name, "group")

    t = "ticket_sale_entries"
    op.add_column(t, sa.Column("supplier_payment", sa.String(14), nullable=True))
    op.add_column(t, sa.Column("supplier_paid_account_id", sa.String(36), sa.ForeignKey("payment_accounts.id", ondelete="RESTRICT"), nullable=True))
    op.add_column(t, sa.Column("supplier_paid_reference", sa.String(120), nullable=True))
    op.add_column(t, sa.Column("supplier_paid_at", sa.DateTime(timezone=True), nullable=True))
    op.add_column(t, sa.Column("supplier_paid_by_user_id", sa.String(36), sa.ForeignKey("users.id", ondelete="RESTRICT"), nullable=True))
    op.add_column(t, sa.Column("airline", sa.String(80), nullable=True))
    op.add_column(t, sa.Column("flight_number", sa.String(12), nullable=True))
    op.add_column(t, sa.Column("departure_at", sa.DateTime(timezone=True), nullable=True))
    op.add_column(t, sa.Column("final_pnr", sa.String(20), nullable=True))
    op.add_column(t, sa.Column("ticket_pdf_key", sa.String(300), nullable=True))
    op.execute("UPDATE ticket_sale_entries SET supplier_payment = 'balance' WHERE supplier_id IS NOT NULL")
    op.create_check_constraint("ck_tse_supplier_payment", t,
                               "supplier_payment IS NULL OR supplier_payment IN ('balance', 'bank_transfer', 'unpaid')")
    op.create_check_constraint("ck_tse_bank_transfer", t,
                               "supplier_payment IS DISTINCT FROM 'bank_transfer'"
                               " OR (supplier_paid_account_id IS NOT NULL AND supplier_paid_reference IS NOT NULL)")
    op.drop_constraint("ck_tse_ticket_status", t, type_="check")
    op.alter_column(t, "ticket_status", type_=sa.String(20), existing_type=sa.String(10), existing_nullable=False)
    op.create_check_constraint("ck_tse_ticket_status", t, "ticket_status IN ('issued', 'on_hold', 'awaiting_final_pnr')")
    op.create_index("ix_tse_awaiting_final_pnr", t, ["departure_at"], postgresql_where=sa.text("ticket_status = 'awaiting_final_pnr'"))

    op.create_table(
        "ticket_sale_passengers",
        sa.Column("id", sa.String(36), primary_key=True),
        sa.Column("sale_id", sa.String(36), sa.ForeignKey("ticket_sale_entries.id", ondelete="RESTRICT"), nullable=False),
        sa.Column("position", sa.SmallInteger(), nullable=False),
        sa.Column("name", sa.String(160), nullable=False),
        sa.Column("ticket_number", sa.String(30), nullable=True),
        sa.Column("cost_minor", sa.BigInteger(), nullable=False),
        sa.Column("sale_minor", sa.BigInteger(), nullable=False),
        sa.CheckConstraint("cost_minor >= 0 AND sale_minor >= 0", name="ck_tsp_amounts"),
        sa.CheckConstraint("position BETWEEN 1 AND 99", name="ck_tsp_position"),
        sa.UniqueConstraint("sale_id", "position", name="ux_tsp_sale_position"),
    )
    op.execute("INSERT INTO ticket_sale_passengers (id, sale_id, position, name, cost_minor, sale_minor)"
               " SELECT gen_random_uuid()::text, id, 1, passenger_name, cost_minor, sale_minor FROM ticket_sale_entries")

    op.create_table(
        "ticket_pdf_uploads",
        sa.Column("asset_key", sa.String(300), primary_key=True),
        sa.Column("user_id", sa.String(36), sa.ForeignKey("users.id", ondelete="RESTRICT"), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.text("clock_timestamp()")),
        sa.Column("claimed_sale_id", sa.String(36), sa.ForeignKey("ticket_sale_entries.id", ondelete="RESTRICT"), nullable=True),
    )


def downgrade() -> None:
    t = "ticket_sale_entries"
    op.drop_table("ticket_pdf_uploads")
    op.drop_table("ticket_sale_passengers")
    op.drop_index("ix_tse_awaiting_final_pnr", table_name=t)
    op.execute("UPDATE ticket_sale_entries SET ticket_status = 'issued' WHERE ticket_status = 'awaiting_final_pnr'")
    op.drop_constraint("ck_tse_ticket_status", t, type_="check")
    op.alter_column(t, "ticket_status", type_=sa.String(10), existing_type=sa.String(20), existing_nullable=False)
    op.create_check_constraint("ck_tse_ticket_status", t, "ticket_status IN ('issued', 'on_hold')")
    op.drop_constraint("ck_tse_bank_transfer", t, type_="check")
    op.drop_constraint("ck_tse_supplier_payment", t, type_="check")
    for column in ("ticket_pdf_key", "final_pnr", "departure_at", "flight_number", "airline", "supplier_paid_by_user_id", "supplier_paid_at",
                   "supplier_paid_reference", "supplier_paid_account_id", "supplier_payment"):
        op.drop_column(t, column)
    op.execute("DELETE FROM suppliers s WHERE s.section = 'group' AND NOT EXISTS (SELECT 1 FROM ticket_sale_entries t WHERE t.supplier_id = s.id)"
               " AND NOT EXISTS (SELECT 1 FROM supplier_wallet_entries e WHERE e.provider_id = s.id)"
               " AND NOT EXISTS (SELECT 1 FROM supplier_charges c WHERE c.provider_id = s.id)")
    op.execute("UPDATE suppliers SET section = 'b2b' WHERE section = 'group'")
    op.drop_constraint("ck_suppliers_section", "suppliers", type_="check")
    op.create_check_constraint("ck_suppliers_section", "suppliers", "section IN ('api', 'direct', 'b2b', 'hotels')")
