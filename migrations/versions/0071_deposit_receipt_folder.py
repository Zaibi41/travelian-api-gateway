"""Agency deposit receipts may live in the agency's own folder (frontend issue 442).

Migration 0064 only allowed keys under payment-proof/deposits/. Receipts are now stored under
payment-proof/agencies/<agency_id>/deposits/, so every new deposit broke that check and nothing was saved.
Both folders are allowed: earlier deposits keep their old keys.

Revision ID: 0071_deposit_receipt_folder
Revises: 0070_audit_actor_link
"""

from alembic import op

revision = "0071_deposit_receipt_folder"
down_revision = "0070_audit_actor_link"
branch_labels = None
depends_on = None

_OLD = "receipt_key LIKE 'payment-proof/deposits/%'"


def upgrade() -> None:
    op.drop_constraint("ck_agency_deposits_key", "agency_deposits", type_="check")
    op.create_check_constraint("ck_agency_deposits_key", "agency_deposits",
                               f"{_OLD} OR receipt_key LIKE 'payment-proof/agencies/%/deposits/%'")


def downgrade() -> None:
    op.drop_constraint("ck_agency_deposits_key", "agency_deposits", type_="check")
    # NOT VALID: deposits already saved in an agency folder stay; only new rows are checked.
    op.execute(f"ALTER TABLE agency_deposits ADD CONSTRAINT ck_agency_deposits_key CHECK ({_OLD}) NOT VALID")
