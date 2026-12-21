"""Pricing rules for FSD Ameer-e-Millat (Group Ticketing): one more supplier allowed on flight_pricing_rules. Additive.

The gateway runs without this migration: the supplier is off by default, and a pricing rule for it is only refused (by this
check) until the migration has run. Nothing else is stored for it: its seat access is a row in agency_provider_access and
its Testing/Live status a row in supplier_settings, both keyed by the code with no list of codes.
"""

from alembic import op

revision = "0068_fsd_ameer_e_millat"
down_revision = "0067_test_provider"
branch_labels = None
depends_on = None

_FLIGHTS = "(product = 'flights' AND supplier IN ('southair', 'sooperfare', 'kyte', 'hitit'))"


def _check(groups: str) -> None:
    op.drop_constraint("ck_fpr_supplier", "flight_pricing_rules", type_="check")
    op.create_check_constraint("ck_fpr_supplier", "flight_pricing_rules", f"{_FLIGHTS} OR (product = 'groups' AND supplier IN ({groups}))")


def upgrade() -> None:
    _check("'dhillu_sahi', 'skypass', 'al_haider', 'al_ayyan', 'fsd_ameer_e_millat'")


def downgrade() -> None:
    op.execute("DELETE FROM flight_pricing_rules WHERE supplier = 'fsd_ameer_e_millat'")
    _check("'dhillu_sahi', 'skypass', 'al_haider', 'al_ayyan'")
