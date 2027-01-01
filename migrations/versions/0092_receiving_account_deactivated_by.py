"""gateway#95: who deactivated a receiving account (payment_accounts.deactivated_by_user_id).

Accounts deactivated after the code was deployed but before this ran are filled in from the audit log. Older ones stay
blank: nobody recorded who did it.
"""

import sqlalchemy as sa
from alembic import op

revision = "0092_account_deactivated_by"
down_revision = "0091_supplier_stock_kyte_hitit"
branch_labels = None
depends_on = None


def upgrade() -> None:
    # Give up (and roll everything back, safe to run again) rather than queue behind a long request and stall all the others.
    op.execute("SET LOCAL lock_timeout = '10s'")
    op.add_column("payment_accounts", sa.Column("deactivated_by_user_id", sa.String(36),
                                                sa.ForeignKey("users.id", ondelete="RESTRICT"), nullable=True))
    op.execute("UPDATE payment_accounts p SET deactivated_by_user_id = (SELECT l.actor_user_id FROM finance_audit_log l"
               " WHERE l.entity_type = 'payment_account' AND l.entity_id = p.id AND l.action = 'receiving_account_deactivated'"
               " ORDER BY l.at DESC, l.id DESC LIMIT 1) WHERE NOT p.active")


def downgrade() -> None:
    op.execute("SET LOCAL lock_timeout = '10s'")
    op.drop_column("payment_accounts", "deactivated_by_user_id")
