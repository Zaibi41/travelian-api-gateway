"""Agencies managed in the admin (Agencies menu). Additive, plus two relaxed constraints.

- agencies: city, parent_agency_id (a sub-agency belongs to one agency) and created_by_user_id (set when a Super Admin
  or Admin adds the agency; NULL for agencies that registered on the website).
- agency_applications: its foreign key now points at agencies(id) instead of the agency's single sign-in, so an
  agency added in the admin needs no sign-in to exist. Added agencies are created approved.
- agency_cognito_assignments: an agency can now have several people (Agency Owner and Agency Staff). Each person still
  belongs to one agency (uq_agency_cognito_identity, uq_assignment_user stay); the primary key moves to (issuer, subject).
"""

import sqlalchemy as sa
from alembic import op

revision = "0045_agencies_admin"
down_revision = "0044_site_pages_branding"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("agencies", sa.Column("city", sa.String(100), nullable=True))
    op.add_column("agencies", sa.Column("parent_agency_id", sa.String(128), sa.ForeignKey("agencies.id", ondelete="RESTRICT"), nullable=True))
    op.add_column("agencies", sa.Column("created_by_user_id", sa.String(36), sa.ForeignKey("users.id", ondelete="RESTRICT"), nullable=True))
    op.create_check_constraint("ck_agencies_not_own_parent", "agencies", "parent_agency_id IS NULL OR parent_agency_id <> id")
    op.create_index("ix_agencies_parent", "agencies", ["parent_agency_id"])
    op.drop_constraint("agency_applications_agency_id_fkey", "agency_applications", type_="foreignkey")
    op.create_foreign_key("agency_applications_agency_id_fkey", "agency_applications", "agencies", ["agency_id"], ["id"], ondelete="RESTRICT")
    op.drop_constraint("agency_cognito_assignments_pkey", "agency_cognito_assignments", type_="primary")
    op.create_primary_key("agency_cognito_assignments_pkey", "agency_cognito_assignments", ["issuer", "subject"])
    op.create_index("ix_agency_assignments_agency", "agency_cognito_assignments", ["agency_id"])


def downgrade() -> None:
    op.drop_index("ix_agency_assignments_agency", table_name="agency_cognito_assignments")
    op.drop_constraint("agency_cognito_assignments_pkey", "agency_cognito_assignments", type_="primary")
    op.create_primary_key("agency_cognito_assignments_pkey", "agency_cognito_assignments", ["agency_id"])
    op.drop_constraint("agency_applications_agency_id_fkey", "agency_applications", type_="foreignkey")
    op.create_foreign_key("agency_applications_agency_id_fkey", "agency_applications", "agency_cognito_assignments", ["agency_id"], ["agency_id"], ondelete="RESTRICT")
    op.drop_index("ix_agencies_parent", table_name="agencies")
    op.drop_constraint("ck_agencies_not_own_parent", "agencies", type_="check")
    for column in ("created_by_user_id", "parent_agency_id", "city"):
        op.drop_column("agencies", column)
