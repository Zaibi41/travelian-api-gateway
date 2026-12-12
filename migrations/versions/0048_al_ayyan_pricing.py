"""Pricing rules for Al Ayyan (Group Ticketing): one more supplier allowed on flight_pricing_rules. Additive."""

from alembic import op

revision = "0048_al_ayyan_pricing"
down_revision = "0047_system_and_pricing"
branch_labels = None
depends_on = None

_FLIGHTS = "(product = 'flights' AND supplier IN ('southair', 'sooperfare', 'kyte'))"


def _check(groups: str) -> None:
    op.drop_constraint("ck_fpr_supplier", "flight_pricing_rules", type_="check")
    op.create_check_constraint("ck_fpr_supplier", "flight_pricing_rules", f"{_FLIGHTS} OR (product = 'groups' AND supplier IN ({groups}))")


def upgrade() -> None:
    _check("'dhillu_sahi', 'skypass', 'al_haider', 'al_ayyan'")


def downgrade() -> None:
    op.execute("DELETE FROM flight_pricing_rules WHERE supplier = 'al_ayyan'")
    _check("'dhillu_sahi', 'skypass', 'al_haider'")
