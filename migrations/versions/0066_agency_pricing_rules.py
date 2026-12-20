"""Per-agency pricing rules (frontend issue 379): a discount or markup for one agency, on top of the global rules.

Additive only: one new table. Without it (the release is deployed before the migration runs) no agency rule applies, so
every price stays as it was; the admin Pricing tab answers 503 until the migration has run.
floor_hit_at: the last time a real price of this rule's discount was limited to Travelian's cost (shown to staff).
"""

import sqlalchemy as sa
from alembic import op

revision = "0066_agency_pricing_rules"
down_revision = "0065_agency_provider_access"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "agency_pricing_rules",
        sa.Column("id", sa.String(36), primary_key=True),
        sa.Column("agency_id", sa.String(128), sa.ForeignKey("agencies.id", ondelete="CASCADE"), nullable=False),
        sa.Column("product", sa.String(10), nullable=False),
        sa.Column("supplier", sa.String(40), nullable=True),
        sa.Column("airline_code", sa.String(3), nullable=True),
        sa.Column("direction", sa.String(10), nullable=False),
        sa.Column("kind", sa.String(10), nullable=False),
        sa.Column("amount_minor", sa.BigInteger, nullable=False, server_default="0"),
        sa.Column("percent_bp", sa.Integer, nullable=True),
        sa.Column("basis", sa.String(10), nullable=False, server_default="total"),
        sa.Column("starts_on", sa.Date, nullable=True),
        sa.Column("ends_on", sa.Date, nullable=True),
        sa.Column("active", sa.Boolean, nullable=False, server_default=sa.true()),
        sa.Column("floor_hit_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("created_by_user_id", sa.String(36), sa.ForeignKey("users.id", ondelete="RESTRICT"), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.text("clock_timestamp()")),
        sa.Column("updated_by_user_id", sa.String(36), sa.ForeignKey("users.id", ondelete="RESTRICT"), nullable=True),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.text("clock_timestamp()")),
        sa.CheckConstraint("product IN ('flights', 'groups', 'hotels')", name="ck_agency_pricing_product"),
        sa.CheckConstraint("direction IN ('discount', 'markup')", name="ck_agency_pricing_direction"),
        sa.CheckConstraint("(kind = 'fixed' AND amount_minor > 0 AND percent_bp IS NULL)"
                           " OR (kind = 'percent' AND amount_minor = 0 AND percent_bp > 0)", name="ck_agency_pricing_value"),
        sa.CheckConstraint("basis IN ('base', 'total')", name="ck_agency_pricing_basis"),
        sa.CheckConstraint("starts_on IS NULL OR ends_on IS NULL OR ends_on >= starts_on", name="ck_agency_pricing_dates"),
    )
    op.create_index("ix_agency_pricing_rules_agency", "agency_pricing_rules", ["agency_id"])


def downgrade() -> None:
    op.drop_table("agency_pricing_rules")
