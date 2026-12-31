"""Each ticket's issue time and issuer (gateway#94).

Additive. Do not run automatically: the owner ships this migration by hand, after the deploy. Issuing works before it runs.
- booking_travelers.ticket_issued_at and ticket_issued_by_user_id.
Tickets already issued are filled from the booking's audit events: who started issuing (when it succeeded), else who first
recorded ticket numbers (group bookings), else who recorded the booking as issued. No audit event: left empty.
"""

import sqlalchemy as sa
from alembic import op

revision = "0087_ticket_issue_records"
down_revision = "0086_booking_owner"
branch_labels = None
depends_on = None


def upgrade() -> None:
    # Give up (and roll everything back, safe to run again) rather than queue behind a long request and stall all the others.
    op.execute("SET LOCAL lock_timeout = '10s'")
    op.add_column("booking_travelers", sa.Column("ticket_issued_at", sa.DateTime(timezone=True), nullable=True))
    op.add_column("booking_travelers", sa.Column("ticket_issued_by_user_id", sa.String(36), nullable=True))
    op.execute("""
        UPDATE booking_travelers t SET ticket_issued_at = e.created_at, ticket_issued_by_user_id = e.actor_user_id
        FROM bookings b, (
            SELECT DISTINCT ON (booking_id) booking_id, actor_user_id, created_at FROM (
                SELECT x.booking_id, x.actor_user_id, x.created_at, x.id,
                       CASE x.action WHEN 'issuance_started' THEN 1 WHEN 'ticket_numbers_recorded' THEN 2 ELSE 3 END AS rank
                FROM booking_events x JOIN bookings k ON k.id = x.booking_id
                WHERE x.action = 'ticket_numbers_recorded'
                   OR (k.issuance_status = 'issued' AND x.action IN
                       ('issuance_started', 'issuance_issued', 'issuance_found_issued', 'issuance_verified', 'issuance_resolved'))
            ) events
            ORDER BY booking_id, rank,
                     CASE WHEN rank = 2 THEN created_at END ASC, created_at DESC, id
        ) e
        WHERE t.booking_id = b.id AND e.booking_id = b.id AND (b.issuance_status = 'issued' OR t.ticket_number IS NOT NULL)
    """)


def downgrade() -> None:
    op.drop_column("booking_travelers", "ticket_issued_by_user_id")
    op.drop_column("booking_travelers", "ticket_issued_at")
