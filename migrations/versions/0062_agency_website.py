"""The agency's website (issue 373): printed in the footer of the agency's own quotations, itineraries and invoices.

Nullable: an agency that has not filled it in prints no website. Existing agencies keep NULL; nothing is invented.
"""

import sqlalchemy as sa
from alembic import op

revision = "0062_agency_website"
down_revision = "0061_quotation_booking"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("agencies", sa.Column("website", sa.String(200), nullable=True))
    op.create_check_constraint("ck_agency_website", "agencies", r"website IS NULL OR (website ~* '^https?://[^[:space:]]+$' AND length(website) <= 200)")


def downgrade() -> None:
    op.drop_constraint("ck_agency_website", "agencies", type_="check")
    op.drop_column("agencies", "website")
