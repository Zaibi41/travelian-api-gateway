"""Ticket quotations: a priced flight offer a sender (agency or Travelian staff) shares with the person who asked for the price.

quotations: the fare as the sender's role priced it when the quotation was made (a snapshot of the flights shown, never
supplier names, cost or margin), the sender's markup, the time it is valid until, and its status (draft, sent, accepted;
expired and expiring come from valid_until). share_token is the unguessable key of the public, read-only view and PDF.
agency_id is the agency that made it, or NULL for Travelian's own.
"""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision = "0060_quotations"
down_revision = "0059_agency_wallet_payments"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "quotations",
        sa.Column("id", sa.String(36), primary_key=True),
        sa.Column("share_token", sa.String(64), nullable=False),
        sa.Column("agency_id", sa.String(128), sa.ForeignKey("agencies.id", ondelete="RESTRICT"), nullable=True),
        sa.Column("created_by_user_id", sa.Text(), nullable=False),
        sa.Column("customer_name", sa.String(120), nullable=True),
        sa.Column("search_request", postgresql.JSONB(), nullable=False),
        sa.Column("itinerary", postgresql.JSONB(), nullable=False),
        sa.Column("currency", sa.String(3), nullable=False),
        sa.Column("fare_minor", sa.BigInteger(), nullable=False),
        sa.Column("markup_minor", sa.BigInteger(), nullable=False, server_default="0"),
        sa.Column("valid_until", sa.DateTime(timezone=True), nullable=False),
        sa.Column("status", sa.String(10), nullable=False, server_default="draft"),
        sa.Column("sent_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("accepted_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("revision", sa.Integer(), nullable=False, server_default="1"),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.CheckConstraint("status IN ('draft', 'sent', 'accepted')", name="ck_quotations_status"),
        sa.CheckConstraint("fare_minor > 0 AND markup_minor >= 0", name="ck_quotations_amounts"),
    )
    op.create_index("ux_quotations_share_token", "quotations", ["share_token"], unique=True)
    op.create_index("ix_quotations_agency_created", "quotations", ["agency_id", "created_at"])


def downgrade() -> None:
    op.drop_index("ix_quotations_agency_created", table_name="quotations")
    op.drop_index("ux_quotations_share_token", table_name="quotations")
    op.drop_table("quotations")
