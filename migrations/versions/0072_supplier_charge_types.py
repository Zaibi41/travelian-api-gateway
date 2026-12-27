"""Reissue, void and penalty charges (travelian#495).

supplier_charges stays append-only; `source` may now also say that a row is an airline's charge or fee for a reissue, a
void or a penalty. Those rows are added to the booking's cost on top of what the ticket itself cost.

Revision ID: 0072_supplier_charge_types
Revises: 0071_deposit_receipt_folder
"""

from alembic import op

revision = "0072_supplier_charge_types"
down_revision = "0071_deposit_receipt_folder"
branch_labels = None
depends_on = None

_OLD = "source IN ('issuance', 'manual', 'supplier_report')"


def upgrade() -> None:
    op.drop_constraint("ck_supplier_charges_source", "supplier_charges", type_="check")
    op.create_check_constraint("ck_supplier_charges_source", "supplier_charges",
                               "source IN ('issuance', 'manual', 'supplier_report', 'reissue', 'void', 'penalty')")


def downgrade() -> None:
    op.drop_constraint("ck_supplier_charges_source", "supplier_charges", type_="check")
    # NOT VALID: rows already saved stay (the table is append-only); only new rows are checked.
    op.execute(f"ALTER TABLE supplier_charges ADD CONSTRAINT ck_supplier_charges_source CHECK ({_OLD}) NOT VALID")
