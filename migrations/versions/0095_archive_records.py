"""Bookings, quotations and customers can be archived (a soft delete) and restored by a Super Admin.

Additive: nothing is deleted or changed. Reads treat a missing column as "not archived", so the gateway may be deployed
before this runs; archiving is refused until it has.
"""

from alembic import op
import sqlalchemy as sa

revision = "0095_archive_records"
down_revision = "0094_group_pricing_all"
branch_labels = None
depends_on = None

_TABLES = ("bookings", "quotations", "saved_people")


def upgrade() -> None:
    op.execute("SET LOCAL lock_timeout = '10s'")
    for table in _TABLES:
        op.add_column(table, sa.Column("archived_at", sa.DateTime(timezone=True), nullable=True))
        op.add_column(table, sa.Column("archived_by_user_id", sa.Text(), nullable=True))


def downgrade() -> None:
    for table in _TABLES:
        op.drop_column(table, "archived_by_user_id")
        op.drop_column(table, "archived_at")
