"""Passengers with only one name on the passport (Zaibi41/travelian#333).

- saved_people: passport_single_name (the passport shows one name; the name is saved as it is, in first_name or in
  last_name, the other left empty), father_husband_name, other_names (other names shown in the passport) and name_note.
  FNU and LNU are never stored here.
- airline_ticket_name_rules: one row per airline (IATA code): how a single-name passenger is written on that airline's
  ticket (filler FNU or LNU), with the source and the date the rule was checked. Seeded only with what the issue gives:
  Etihad (EY) and Qatar Airways (QR). Every other airline counts as "no rule" until staff add one.

Numbering: the next free number after origin/main's highest (0056) when written.
"""

import sqlalchemy as sa
from alembic import op

revision = "0057_single_name_passengers_333"
down_revision = "0056_ticket_sale_dates"
branch_labels = None
depends_on = None

ISSUE = "Zaibi41/travelian#333"


def upgrade() -> None:
    op.add_column("saved_people", sa.Column("passport_single_name", sa.Boolean(), nullable=False, server_default=sa.false()))
    op.add_column("saved_people", sa.Column("father_husband_name", sa.String(64), nullable=True))
    op.add_column("saved_people", sa.Column("other_names", sa.String(128), nullable=True))
    op.add_column("saved_people", sa.Column("name_note", sa.String(200), nullable=True))
    op.create_check_constraint("ck_saved_people_one_name", "saved_people",
                               "NOT passport_single_name OR ((first_name = '') <> (last_name = ''))")
    op.create_table(
        "airline_ticket_name_rules",
        sa.Column("airline_code", sa.String(3), primary_key=True),
        sa.Column("airline_name", sa.String(80), nullable=False),
        sa.Column("filler", sa.String(3), nullable=False),
        sa.Column("source", sa.String(300), nullable=False),
        sa.Column("checked_on", sa.Date(), nullable=False),
        sa.Column("updated_by_user_id", sa.String(36), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.CheckConstraint("filler IN ('FNU', 'LNU')", name="ck_airline_ticket_name_rules_filler"),
        sa.CheckConstraint("airline_code = upper(airline_code)", name="ck_airline_ticket_name_rules_code"),
    )
    # checked_on is the date of the issue the formats come from.
    for code, name in (("EY", "Etihad Airways"), ("QR", "Qatar Airways")):
        op.execute(sa.text("INSERT INTO airline_ticket_name_rules (airline_code, airline_name, filler, source, checked_on)"
                           " VALUES (:c, :n, 'FNU', :s, DATE '2026-12-14')").bindparams(c=code, n=name, s=ISSUE))


def downgrade() -> None:
    op.drop_table("airline_ticket_name_rules")
    op.drop_constraint("ck_saved_people_one_name", "saved_people", type_="check")
    for column in ("name_note", "other_names", "father_husband_name", "passport_single_name"):
        op.drop_column("saved_people", column)
