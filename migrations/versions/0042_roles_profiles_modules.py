"""Users & Roles (admin menu cleanup, 2026-11): two more roles, user names and emails, and module access per role.

- roles: 5 admin (back office; sees supplier names, cost and margin like super_admin) and 6 agency_staff.
- users: email, display_name and cognito_username, saved from the user's verified Cognito ID token at sign-in
  (POST /v1/auth/me/profile). Empty until the user signs in once after this release.
- role_module_access: per role, per admin menu module, "view" or "edit" (no row = no access). Super Admin is not
  stored: it always has full access and cannot be edited. Customers are not managed here.
  The seeded levels match what each role could open before this change, so nothing changes until a Super Admin
  edits them (Users > Roles). Every change is written to finance_audit_log by the gateway.
Additive only.
"""

import sqlalchemy as sa
from alembic import op

revision = "0042_roles_profiles_modules"
down_revision = "0041_flight_pricing_rules"
branch_labels = None
depends_on = None

MODULES = ("dashboard", "bookings", "customers", "finance", "b2b", "pricing", "integrations", "users", "reports",
           "website", "system")

# role_id -> {module: level}
DEFAULTS = {
    5: {  # admin
        "dashboard": "edit", "bookings": "edit", "customers": "edit", "finance": "edit", "b2b": "edit",
        "pricing": "edit", "integrations": "view", "users": "edit", "reports": "edit", "website": "edit", "system": "edit",
    },
    4: {  # staff
        "dashboard": "view", "bookings": "edit", "customers": "edit", "finance": "edit", "reports": "view",
    },
    2: {  # agency_owner
        "dashboard": "view", "bookings": "edit", "customers": "edit", "finance": "view", "pricing": "view",
        "users": "edit", "reports": "view", "system": "view",
    },
    6: {  # agency_staff
        "dashboard": "view", "bookings": "edit", "customers": "edit", "finance": "view", "users": "view", "system": "view",
    },
}


def upgrade() -> None:
    op.execute("INSERT INTO roles (id, name) VALUES (5, 'admin'), (6, 'agency_staff') ON CONFLICT (id) DO NOTHING")
    op.add_column("users", sa.Column("email", sa.String(320), nullable=True))
    op.add_column("users", sa.Column("display_name", sa.String(200), nullable=True))
    op.add_column("users", sa.Column("cognito_username", sa.String(128), nullable=True))
    op.add_column("users", sa.Column("profile_synced_at", sa.DateTime(timezone=True), nullable=True))
    op.create_index("ix_users_email", "users", [sa.text("lower(email)")])
    table = op.create_table(
        "role_module_access",
        sa.Column("role_id", sa.SmallInteger(), sa.ForeignKey("roles.id", ondelete="RESTRICT"), primary_key=True),
        sa.Column("module", sa.String(32), primary_key=True),
        sa.Column("level", sa.String(8), nullable=False),
        sa.Column("updated_by_user_id", sa.String(36), sa.ForeignKey("users.id", ondelete="RESTRICT"), nullable=True),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.text("clock_timestamp()")),
        sa.CheckConstraint("level IN ('view', 'edit')", name="ck_rma_level"),
        sa.CheckConstraint("module IN (" + ", ".join(f"'{m}'" for m in MODULES) + ")", name="ck_rma_module"),
        sa.CheckConstraint("role_id IN (2, 4, 5, 6)", name="ck_rma_role"),
    )
    op.bulk_insert(table, [
        {"role_id": role, "module": module, "level": level}
        for role, levels in DEFAULTS.items() for module, level in levels.items()
    ])


def downgrade() -> None:
    op.drop_table("role_module_access")
    op.drop_index("ix_users_email", table_name="users")
    for column in ("profile_synced_at", "cognito_username", "display_name", "email"):
        op.drop_column("users", column)
    op.execute("DELETE FROM roles WHERE id IN (5, 6) AND NOT EXISTS (SELECT 1 FROM users WHERE role_id IN (5, 6))")
