"""One logo per agency, printed on the agency's own tickets and itineraries.

agency_logos: the image bytes (PNG or JPEG, at most 512 KB, checked on upload), its media type and when it was set.
Removing the logo deletes the row; tickets then print Travelian's logo again.
"""

import sqlalchemy as sa
from alembic import op

revision = "0058_agency_logo"
down_revision = "0057_single_name_passengers_333"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "agency_logos",
        sa.Column("agency_id", sa.String(128), sa.ForeignKey("agencies.id", ondelete="CASCADE"), primary_key=True),
        sa.Column("media_type", sa.Text(), nullable=False),
        sa.Column("content", sa.LargeBinary(), nullable=False),
        sa.Column("updated_by_user_id", sa.Text(), nullable=True),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.CheckConstraint("media_type IN ('image/png', 'image/jpeg')", name="agency_logos_media_type"),
        sa.CheckConstraint("octet_length(content) BETWEEN 1 AND 524288", name="agency_logos_size"),
    )


def downgrade() -> None:
    op.drop_table("agency_logos")
