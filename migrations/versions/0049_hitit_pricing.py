"""Pricing rules for PIA through Hitit (Live Ticketing): one more flight supplier allowed on flight_pricing_rules. Additive."""

from alembic import op

revision = "0049_hitit_pricing"
down_revision = "0048_al_ayyan_pricing"
branch_labels = None
depends_on = None

_GROUPS = "(product = 'groups' AND supplier IN ('dhillu_sahi', 'skypass', 'al_haider', 'al_ayyan'))"


def _check(flights: str) -> None:
    op.drop_constraint("ck_fpr_supplier", "flight_pricing_rules", type_="check")
    op.create_check_constraint("ck_fpr_supplier", "flight_pricing_rules", f"(product = 'flights' AND supplier IN ({flights})) OR {_GROUPS}")


def upgrade() -> None:
    _check("'southair', 'sooperfare', 'kyte', 'hitit'")


def downgrade() -> None:
    op.execute("DELETE FROM flight_pricing_rules WHERE supplier = 'hitit'")
    _check("'southair', 'sooperfare', 'kyte'")
