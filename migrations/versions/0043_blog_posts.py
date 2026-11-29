"""Blog posts (Website > Blog), replacing the legacy /content/blog-posts Lambda. Additive only.

- status draft or published; posts are never deleted (Unpublish turns one back into a draft).
- slug: made from the title when the post is created, unique, and kept when the title changes so links don't break.
- cover_key: the S3 object key (site/blog/...). published_at: when it was first published.
"""

import sqlalchemy as sa
from alembic import op

revision = "0043_blog_posts"
down_revision = "0042_roles_profiles_modules"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "blog_posts",
        sa.Column("id", sa.String(36), primary_key=True),
        sa.Column("slug", sa.String(120), nullable=False, unique=True),
        sa.Column("title", sa.String(160), nullable=False),
        sa.Column("summary", sa.String(400), nullable=False),
        sa.Column("content", sa.Text(), nullable=False),
        sa.Column("cover_key", sa.String(300), nullable=True),
        sa.Column("status", sa.String(10), nullable=False),
        sa.Column("revision", sa.Integer(), nullable=False, server_default="1"),
        sa.Column("published_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("created_by_user_id", sa.String(36), sa.ForeignKey("users.id", ondelete="RESTRICT"), nullable=True),
        sa.Column("updated_by_user_id", sa.String(36), sa.ForeignKey("users.id", ondelete="RESTRICT"), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.text("clock_timestamp()")),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.text("clock_timestamp()")),
        sa.CheckConstraint("status IN ('draft', 'published')", name="ck_blog_status"),
        sa.CheckConstraint("status = 'draft' OR published_at IS NOT NULL", name="ck_blog_published_at"),
    )


def downgrade() -> None:
    op.drop_table("blog_posts")
