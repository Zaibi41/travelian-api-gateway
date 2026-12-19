"""Providers: Testing / Live status (frontend issue 377). Additive.

supplier_settings.status is 'testing' or 'live' and is separate from `environment` (which is the supplier's own test or live
system). A Testing provider is searched and shown to Super Admin and Admin only. Kyte, Hitit and Al Ayyan start as Testing;
every other provider, and any supplier with no row, is live. No rows are added: the built-in list covers a supplier with no row.
"""

import sqlalchemy as sa
from alembic import op

revision = "0062_supplier_status"
down_revision = "0061_quotation_booking"
branch_labels = None
depends_on = None

TESTING = ("kyte", "hitit", "al_ayyan")


def upgrade() -> None:
    op.add_column("supplier_settings", sa.Column("status", sa.String(10), nullable=False, server_default="live"))
    op.create_check_constraint("ck_supplier_settings_status", "supplier_settings", "status IN ('testing', 'live')")
    # A supplier with no row is Testing or live by the built-in list (app.services.suppliers.DEFAULT_TESTING); one that
    # already has a row (switched off, reordered, relabelled) must keep that start too.
    op.execute(sa.text("UPDATE supplier_settings SET status = 'testing' WHERE code IN :codes")
               .bindparams(sa.bindparam("codes", value=TESTING, expanding=True)))


def downgrade() -> None:
    op.drop_constraint("ck_supplier_settings_status", "supplier_settings", type_="check")
    op.drop_column("supplier_settings", "status")
