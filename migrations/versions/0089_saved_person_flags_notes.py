"""Flags and notes on saved people (Customers & Travelers, gateway#112).

Additive: two new tables; nothing existing changes.
- saved_person_flags: a restricted flag with its reason. A cleared flag is kept (cleared_at, cleared_by_user_id);
  a person has at most one open flag.
- saved_person_notes: notes staff add to a saved person.

Revision ID: 0089_saved_person_flags_notes
Revises: 0088_booking_fare_breakdown
"""

import sqlalchemy as sa
from alembic import op

revision = "0089_saved_person_flags_notes"
down_revision = "0088_booking_fare_breakdown"
branch_labels = None
depends_on = None


def _person_column():
    return sa.Column("person_id", sa.String(36), sa.ForeignKey("saved_people.id", ondelete="RESTRICT"), nullable=False)


def _user_column(name: str, nullable: bool = False):
    return sa.Column(name, sa.String(36), sa.ForeignKey("users.id", ondelete="RESTRICT"), nullable=nullable)


def _time_column(name: str):
    return sa.Column(name, sa.DateTime(timezone=True), nullable=False, server_default=sa.text("clock_timestamp()"))


def upgrade() -> None:
    # Give up (and roll everything back, safe to run again) rather than queue behind a long request and stall all the others.
    op.execute("SET LOCAL lock_timeout = '10s'")
    op.create_table(
        "saved_person_flags",
        sa.Column("id", sa.String(36), primary_key=True),
        _person_column(),
        sa.Column("reason", sa.String(500), nullable=False),
        _user_column("flagged_by_user_id"),
        _time_column("flagged_at"),
        _user_column("cleared_by_user_id", nullable=True),
        sa.Column("cleared_at", sa.DateTime(timezone=True), nullable=True),
    )
    op.create_index("uq_saved_person_flags_open", "saved_person_flags", ["person_id"], unique=True,
                    postgresql_where=sa.text("cleared_at IS NULL"))
    op.create_table(
        "saved_person_notes",
        sa.Column("id", sa.String(36), primary_key=True),
        _person_column(),
        sa.Column("note", sa.String(500), nullable=False),
        _user_column("created_by_user_id"),
        _time_column("created_at"),
    )
    op.create_index("ix_saved_person_notes_person", "saved_person_notes", ["person_id", "created_at"])


def downgrade() -> None:
    op.drop_index("ix_saved_person_notes_person", table_name="saved_person_notes")
    op.drop_table("saved_person_notes")
    op.drop_index("uq_saved_person_flags_open", table_name="saved_person_flags")
    op.drop_table("saved_person_flags")
