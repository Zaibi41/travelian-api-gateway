"""A group pricing rule may be for all suppliers: 'all' is allowed as the supplier of a groups rule.

Additive: no existing rule changes. Until this has run, saving an all-suppliers rule is refused. Code older than this
migration matches no fare to such a rule.
"""

from alembic import op

revision = "0094_group_pricing_all"
down_revision = "0093_group_pricing_route"
branch_labels = None
depends_on = None

_FLIGHTS = "(product = 'flights' AND supplier IN ('southair', 'sooperfare', 'kyte', 'hitit'))"
_GROUPS = "'dhillu_sahi', 'skypass', 'al_haider', 'al_ayyan', 'fsd_ameer_e_millat'"


def _check(groups: str) -> None:
    op.execute("SET LOCAL lock_timeout = '10s'")
    op.drop_constraint("ck_fpr_supplier", "flight_pricing_rules", type_="check")
    op.create_check_constraint("ck_fpr_supplier", "flight_pricing_rules", f"{_FLIGHTS} OR (product = 'groups' AND supplier IN ({groups}))")


def upgrade() -> None:
    _check(f"{_GROUPS}, 'all'")


def downgrade() -> None:
    op.execute("DELETE FROM flight_pricing_rules WHERE supplier = 'all'")
    _check(_GROUPS)
