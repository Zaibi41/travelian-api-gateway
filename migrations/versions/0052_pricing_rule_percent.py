"""Flight pricing rules: a percentage, on the base fare or the total fare, besides a fixed amount.

- kind: 'fixed' (amount_minor, Rs per passenger, as before) or 'percent' (percent_bp, hundredths of a percent, plus or
  minus, at most 50% either way). Every existing rule is 'fixed', so no price changes.
- basis: what a percentage is taken from: 'total' (the supplier's total fare) or 'base' (its base fare; the total when
  the supplier sends no base fare). A fixed amount is the same either way, so a fixed rule is always 'total'.
- Group fare rules may be a percentage too, of the total only (group suppliers send only a total).
"""

from alembic import op
import sqlalchemy as sa

revision = "0052_pricing_rule_percent"
down_revision = "0051_hotelbeds_supplier"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("flight_pricing_rules", sa.Column("kind", sa.String(10), nullable=False, server_default="fixed"))
    op.add_column("flight_pricing_rules", sa.Column("percent_bp", sa.Integer(), nullable=True))
    op.add_column("flight_pricing_rules", sa.Column("basis", sa.String(10), nullable=False, server_default="total"))
    op.drop_constraint("ck_fpr_amount", "flight_pricing_rules", type_="check")
    op.create_check_constraint(
        "ck_fpr_amount", "flight_pricing_rules",
        "(kind = 'fixed' AND percent_bp IS NULL AND basis = 'total'"
        " AND amount_minor <> 0 AND amount_minor % 100 = 0 AND amount_minor BETWEEN -10000000 AND 10000000)"
        " OR (kind = 'percent' AND amount_minor = 0 AND (basis = 'total' OR (basis = 'base' AND product = 'flights'))"
        " AND percent_bp IS NOT NULL AND percent_bp <> 0 AND percent_bp BETWEEN -5000 AND 5000)")


def downgrade() -> None:
    op.execute("DELETE FROM flight_pricing_rules WHERE kind = 'percent'")
    op.drop_constraint("ck_fpr_amount", "flight_pricing_rules", type_="check")
    op.create_check_constraint("ck_fpr_amount", "flight_pricing_rules",
                               "amount_minor <> 0 AND amount_minor % 100 = 0 AND amount_minor BETWEEN -10000000 AND 10000000")
    op.drop_column("flight_pricing_rules", "basis")
    op.drop_column("flight_pricing_rules", "percent_bp")
    op.drop_column("flight_pricing_rules", "kind")
