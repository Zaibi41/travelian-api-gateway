"""Customer board with follow-up dates (travelian#474).

customer_board_cards: one enquiry an agency (or Travelian, agency_id NULL) is following up: the customer's name and
contact as typed, optionally the saved customer and the quotation it belongs to, its stage, the next follow-up date and a
short note. reminded_for is the follow-up date a reminder was already emailed for, so each date is sent once.

Revision ID: 0075_customer_board
Revises: 0072_supplier_charge_types
"""

import sqlalchemy as sa
from alembic import op

revision = "0075_customer_board"
down_revision = "0072_supplier_charge_types"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "customer_board_cards",
        sa.Column("id", sa.String(36), primary_key=True),
        sa.Column("agency_id", sa.String(128), sa.ForeignKey("agencies.id", ondelete="RESTRICT"), nullable=True),
        sa.Column("created_by_user_id", sa.Text(), nullable=False),
        sa.Column("customer_name", sa.String(120), nullable=False),
        sa.Column("phone", sa.String(20), nullable=True),
        sa.Column("email", sa.String(254), nullable=True),
        sa.Column("person_id", sa.String(36), sa.ForeignKey("saved_people.id", ondelete="SET NULL"), nullable=True),
        sa.Column("quotation_id", sa.String(36), sa.ForeignKey("quotations.id", ondelete="SET NULL"), nullable=True),
        sa.Column("stage", sa.String(10), nullable=False, server_default="enquiry"),
        sa.Column("follow_up_on", sa.Date(), nullable=True),
        sa.Column("note", sa.String(500), nullable=True),
        sa.Column("reminded_for", sa.Date(), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.CheckConstraint("stage IN ('enquiry', 'quoted', 'accepted', 'won', 'lost')", name="ck_customer_board_stage"),
    )
    op.create_index("ix_customer_board_agency", "customer_board_cards", ["agency_id", "stage"])
    op.create_index("ix_customer_board_follow_up", "customer_board_cards", ["follow_up_on"])


def downgrade() -> None:
    op.drop_index("ix_customer_board_follow_up", table_name="customer_board_cards")
    op.drop_index("ix_customer_board_agency", table_name="customer_board_cards")
    op.drop_table("customer_board_cards")
