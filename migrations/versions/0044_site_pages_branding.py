"""Website > Pages and Branding. Additive only.

- site_pages: edited text of a public page (about, terms, privacy, refund), one JSON object of text fields per page.
  No row = the website's built-in text.
- site_contact: the phone, WhatsApp and email in the website's header, footer and policy pages. No row = built in.
- site_assets (0023) also holds the slots site_logo_dark and favicon.
"""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision = "0044_site_pages_branding"
down_revision = "0043_blog_posts"
branch_labels = None
depends_on = None


def _who():
    return [sa.Column("updated_by_user_id", sa.String(36), sa.ForeignKey("users.id", ondelete="RESTRICT"), nullable=True),
            sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.text("clock_timestamp()"))]


def upgrade() -> None:
    op.create_table(
        "site_pages",
        sa.Column("slug", sa.String(20), primary_key=True),
        sa.Column("content", postgresql.JSONB(), nullable=False),
        *_who(),
        sa.CheckConstraint("slug IN ('about', 'terms', 'privacy', 'refund')", name="ck_site_pages_slug"),
    )
    op.create_table(
        "site_contact",
        sa.Column("id", sa.SmallInteger(), primary_key=True),
        sa.Column("phone", sa.String(24), nullable=False),
        sa.Column("whatsapp", sa.String(24), nullable=False),
        sa.Column("email", sa.String(254), nullable=False),
        *_who(),
        sa.CheckConstraint("id = 1", name="ck_site_contact_single"),
    )


def downgrade() -> None:
    op.drop_table("site_contact")
    op.drop_table("site_pages")
