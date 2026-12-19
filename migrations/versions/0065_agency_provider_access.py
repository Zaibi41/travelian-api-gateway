"""Agency provider access (frontend issue 378): which providers each agency may search and book.

- agency_provider_access: one row per agency and provider that is turned on. No row = off, so a new agency (and a
  provider added later) starts with nothing. A sub-agency has its own rows. Who changed it and when is in
  finance_audit_log.
- Snapshot: every agency that exists and is approved keeps what it can use today, that is every provider that is Live at
  the moment of this migration (supplier_settings.status, else the built-in default). Testing providers are not copied:
  agencies can't use them today. Agencies still waiting for a decision (or rejected) get nothing.
"""

import sqlalchemy as sa
from alembic import op

revision = "0065_agency_provider_access"
down_revision = "0064_agency_deposits"
branch_labels = None
depends_on = None

#: The providers (not payment gateways) at this revision, with the status each has without a supplier_settings row.
PROVIDERS = (("southair", "live"), ("sooperfare", "live"), ("kyte", "testing"), ("hitit", "testing"),
             ("dhillu_sahi", "live"), ("skypass", "live"), ("al_haider", "live"), ("al_ayyan", "testing"),
             ("ratehawk", "live"), ("hotelbeds", "live"))


def upgrade() -> None:
    op.create_table(
        "agency_provider_access",
        sa.Column("agency_id", sa.String(128), sa.ForeignKey("agencies.id", ondelete="CASCADE"), primary_key=True),
        sa.Column("provider_code", sa.String(40), primary_key=True),
        sa.Column("updated_by_user_id", sa.String(36), sa.ForeignKey("users.id", ondelete="RESTRICT"), nullable=True),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.text("clock_timestamp()")),
    )
    values = ", ".join(f"('{code}', '{status}')" for code, status in PROVIDERS)
    op.execute(
        "INSERT INTO agency_provider_access (agency_id, provider_code)"
        f" SELECT a.id, p.code FROM agencies a CROSS JOIN (VALUES {values}) AS p(code, default_status)"
        " LEFT JOIN supplier_settings s ON s.code = p.code"
        " WHERE COALESCE(s.status, p.default_status) = 'live'"
        " AND NOT EXISTS (SELECT 1 FROM agency_applications x WHERE x.agency_id = a.id AND x.status <> 'approved')"
    )


def downgrade() -> None:
    op.drop_table("agency_provider_access")
