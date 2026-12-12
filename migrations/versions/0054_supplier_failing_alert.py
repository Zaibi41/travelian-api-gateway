"""Supplier API failing alert: supplier_health.alerted_at.

Set when the "API failing" email for the current failure has gone out, cleared when the supplier answers again (then the
"working again" email goes). So each outage is emailed once, whichever gateway process sees it. Nullable, no backfill.
"""

from alembic import op
import sqlalchemy as sa

revision = "0054_supplier_failing_alert"
down_revision = "0053_ticket_sale_purchase"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("supplier_health", sa.Column("alerted_at", sa.DateTime(timezone=True), nullable=True))


def downgrade() -> None:
    op.drop_column("supplier_health", "alerted_at")
