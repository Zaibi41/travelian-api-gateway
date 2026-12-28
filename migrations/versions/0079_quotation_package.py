"""Package lines of a quotation: hotel, visa and transfer/other service lines, a discount and the amount received.

quotations.package holds what the sender typed (selling rates in minor units, never supplier cost or margin); every total is
worked out by the gateway when it is read. NULL: a fare-only quotation, as before.
"""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision = "0079_quotation_package"
down_revision = "0075_customer_board"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("quotations", sa.Column("package", postgresql.JSONB(), nullable=True))


def downgrade() -> None:
    op.drop_column("quotations", "package")
