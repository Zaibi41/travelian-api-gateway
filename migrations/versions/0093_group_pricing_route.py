"""gateway#106: a group pricing rule may be for one route only (flight_pricing_rules.route, e.g. 'LHE-JED').

Additive: every existing rule gets NULL (all routes), so no price changes. The gateway works before this has run: rules
are read without the column, and only saving a rule with a route is refused.

The route is part of the one-rule-per-scope index. Code older than this migration does not know the column and would
apply a route rule to every route: downgrade (which removes route rules) when rolling the code back.
"""

import sqlalchemy as sa
from alembic import op

revision = "0093_group_pricing_route"
down_revision = "0092_account_deactivated_by"
branch_labels = None
depends_on = None

_SCOPE = ["supplier", sa.text("coalesce(source, '')"), sa.text("coalesce(airline_code, '')")]


def upgrade() -> None:
    # Give up (and roll everything back, safe to run again) rather than queue behind a long request and stall all the others.
    op.execute("SET LOCAL lock_timeout = '10s'")
    op.add_column("flight_pricing_rules", sa.Column("route", sa.String(7), nullable=True))
    op.create_check_constraint("ck_fpr_route", "flight_pricing_rules",
                               "route IS NULL OR (product = 'groups' AND route ~ '^[A-Z]{3}-[A-Z]{3}$')")
    op.drop_index("ux_fpr_scope", table_name="flight_pricing_rules")
    op.create_index("ux_fpr_scope", "flight_pricing_rules",
                    ["product", *_SCOPE, sa.text("coalesce(route, '')"), "channel"], unique=True)


def downgrade() -> None:
    op.execute("SET LOCAL lock_timeout = '10s'")
    # The old code can't apply a route: it would price every route with the rule.
    op.execute("DELETE FROM flight_pricing_rules WHERE route IS NOT NULL")
    op.drop_index("ux_fpr_scope", table_name="flight_pricing_rules")
    op.create_index("ux_fpr_scope", "flight_pricing_rules", ["product", *_SCOPE, "channel"], unique=True)
    op.drop_constraint("ck_fpr_route", "flight_pricing_rules", type_="check")
    op.drop_column("flight_pricing_rules", "route")
