"""Integrations > Suppliers and Payments. Additive only.

- supplier_settings: one row per supplier or payment gateway that was changed in the admin (on/off, priority, which
  environment its credentials are for, a group supplier's public label and category). No row = the built-in defaults.
- supplier_health: the last answer of each supplier in real use (no extra supplier calls are made for it).
"""

import sqlalchemy as sa
from alembic import op

revision = "0046_suppliers"
down_revision = "0045_agencies_admin"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "supplier_settings",
        sa.Column("code", sa.String(40), primary_key=True),
        sa.Column("enabled", sa.Boolean(), nullable=False, server_default=sa.true()),
        sa.Column("priority", sa.SmallInteger(), nullable=True),
        sa.Column("environment", sa.String(10), nullable=True),
        sa.Column("public_label", sa.String(60), nullable=True),
        sa.Column("category", sa.String(60), nullable=True),
        sa.Column("updated_by_user_id", sa.String(36), sa.ForeignKey("users.id", ondelete="RESTRICT"), nullable=True),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.text("clock_timestamp()")),
        sa.CheckConstraint("environment IN ('live', 'test')", name="ck_supplier_settings_environment"),
    )
    op.create_table(
        "supplier_health",
        sa.Column("code", sa.String(40), primary_key=True),
        sa.Column("checked_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("ok", sa.Boolean(), nullable=False),
        sa.Column("error_code", sa.String(80), nullable=True),
        sa.Column("last_ok_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("failing_since", sa.DateTime(timezone=True), nullable=True),
    )


def downgrade() -> None:
    op.drop_table("supplier_health")
    op.drop_table("supplier_settings")
