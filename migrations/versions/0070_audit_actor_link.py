"""Deleting users: the audit log keeps the actor's id but no longer holds their user row in place.

The log is append-only, so without this a person who ever set their own password could never be deleted. The app
(app.db.account_deletion) still refuses to delete anyone who did something to another record.

Revision ID: 0070_audit_actor_link
Revises: 0069_agency_books
"""

from alembic import op

revision = "0070_audit_actor_link"
down_revision = "0069_agency_books"
branch_labels = None
depends_on = None


def upgrade() -> None:
    # PostgreSQL's default name for the key migration 0028 created; written out so offline SQL can be generated.
    op.drop_constraint("finance_audit_log_actor_user_id_fkey", "finance_audit_log", type_="foreignkey")


def downgrade() -> None:
    # NOT VALID: entries of deleted users stay; only new rows are checked.
    op.execute("ALTER TABLE finance_audit_log ADD CONSTRAINT finance_audit_log_actor_user_id_fkey"
               " FOREIGN KEY (actor_user_id) REFERENCES users (id) ON DELETE RESTRICT NOT VALID")
