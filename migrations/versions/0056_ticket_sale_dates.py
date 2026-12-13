"""Ticket Sale Entry: Booked on, Issued on, ticketing deadline and the supplier booking reference (travelian#317).

- booked_at: when the ticket was booked (required on new entries; the gateway checks it).
- issued_at: when the ticket was issued (required when the status is Issued, never earlier than booked_at).
- ticketing_deadline: an on-hold ticket's deadline; staff are alerted 2 hours before it (deadline_alerted_at, once per
  deadline: cleared when the deadline changes).
- supplier_booking_ref: the supplier's own booking reference (e.g. SPA-ZCP), optional.
submitted_at stays the system's own "Entry created" time. The supplier ledger and the Finance overview date an entry by
issued_at (booked_at until it is issued).

Existing entries: booked_at = submitted_at; issued entries get issued_at = when Finance confirmed them (else submitted_at).
"""

import sqlalchemy as sa
from alembic import op

revision = "0056_ticket_sale_dates"
down_revision = "0055_expenses"
branch_labels = None
depends_on = None

T = "ticket_sale_entries"


def upgrade() -> None:
    op.add_column(T, sa.Column("booked_at", sa.DateTime(timezone=True), nullable=True))
    op.add_column(T, sa.Column("issued_at", sa.DateTime(timezone=True), nullable=True))
    op.add_column(T, sa.Column("ticketing_deadline", sa.DateTime(timezone=True), nullable=True))
    op.add_column(T, sa.Column("supplier_booking_ref", sa.String(40), nullable=True))
    op.add_column(T, sa.Column("deadline_alerted_at", sa.DateTime(timezone=True), nullable=True))
    op.execute("UPDATE ticket_sale_entries SET booked_at = submitted_at")
    op.execute("UPDATE ticket_sale_entries SET issued_at = COALESCE(confirmed_at, submitted_at) WHERE ticket_status = 'issued'")
    op.create_check_constraint("ck_tse_issued_after_booked", T, "issued_at IS NULL OR booked_at IS NULL OR issued_at >= booked_at")
    op.create_index("ix_tse_issued_at", T, ["issued_at"])
    op.create_index("ix_tse_ticketing_deadline", T, ["ticketing_deadline"],
                    postgresql_where=sa.text("ticket_status = 'on_hold' AND deadline_alerted_at IS NULL"))


def downgrade() -> None:
    op.drop_index("ix_tse_ticketing_deadline", table_name=T)
    op.drop_index("ix_tse_issued_at", table_name=T)
    op.drop_constraint("ck_tse_issued_after_booked", T, type_="check")
    for column in ("deadline_alerted_at", "supplier_booking_ref", "ticketing_deadline", "issued_at", "booked_at"):
        op.drop_column(T, column)
