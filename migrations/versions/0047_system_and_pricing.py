"""System (Settings, Announcements, Logs) and Pricing rules. Additive, plus one widened check and one wider unique index.

- notification_settings: one row. Who gets staff alerts by email, which channels are on, and the safe journey reminder.
  No row = the server's own settings (NOTIFY_EMAIL_ENABLED, NOTIFY_EMAILS), reminders off.
- journey_reminders: the reminders sent, so nobody gets one twice.
- admin_announcements.audience: staff (as until now), agencies or both. Their events can also be "update".
- job_runs: the last run of each background job. error_events: what failed, for Logs > Errors.
- flight_pricing_rules: product (flights or groups; existing rules are flights) and channel (b2c, b2b or both; existing
  rules are both). Group suppliers can have rules. One rule per product, supplier, source, airline and channel.
"""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision = "0047_system_and_pricing"
down_revision = "0046_suppliers"
branch_labels = None
depends_on = None

_SCOPE = ["supplier", sa.text("coalesce(source, '')"), sa.text("coalesce(airline_code, '')")]


def upgrade() -> None:
    op.create_table(
        "notification_settings",
        sa.Column("id", sa.SmallInteger(), primary_key=True),
        sa.Column("emails", postgresql.ARRAY(sa.String(254)), nullable=False),
        sa.Column("email_enabled", sa.Boolean(), nullable=False),
        sa.Column("reminder_enabled", sa.Boolean(), nullable=False, server_default=sa.false()),
        sa.Column("reminder_hours", sa.SmallInteger(), nullable=False, server_default="24"),
        sa.Column("reminder_text", sa.String(1000), nullable=True),
        sa.Column("updated_by_user_id", sa.String(36), sa.ForeignKey("users.id", ondelete="RESTRICT"), nullable=True),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.text("clock_timestamp()")),
        sa.CheckConstraint("id = 1", name="ck_notification_settings_single"),
        sa.CheckConstraint("reminder_hours BETWEEN 1 AND 168", name="ck_notification_settings_hours"),
    )
    op.create_table(
        "journey_reminders",
        sa.Column("booking_id", sa.String(36), sa.ForeignKey("bookings.id", ondelete="RESTRICT"), primary_key=True),
        sa.Column("departure", sa.String(40), primary_key=True),
        sa.Column("sent_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.text("clock_timestamp()")),
        sa.Column("ok", sa.Boolean(), nullable=True),
    )
    op.add_column("admin_announcements", sa.Column("audience", sa.String(10), nullable=False, server_default="staff"))
    op.create_check_constraint("ck_admin_announcements_audience", "admin_announcements", "audience IN ('staff', 'agencies', 'both')")
    op.drop_constraint("ck_admin_announcement_events_action", "admin_announcement_events", type_="check")
    op.create_check_constraint("ck_admin_announcement_events_action", "admin_announcement_events", "action IN ('create', 'update', 'end', 'delete')")
    op.create_table(
        "job_runs",
        sa.Column("job", sa.String(40), primary_key=True),
        sa.Column("last_run_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("ok", sa.Boolean(), nullable=False),
        sa.Column("message", sa.String(300), nullable=True),
        sa.Column("next_run_at", sa.DateTime(timezone=True), nullable=True),
    )
    op.create_table(
        "error_events",
        sa.Column("id", sa.BigInteger(), sa.Identity(), primary_key=True),
        sa.Column("at", sa.DateTime(timezone=True), nullable=False, server_default=sa.text("clock_timestamp()")),
        sa.Column("area", sa.String(10), nullable=False),
        sa.Column("message", sa.String(300), nullable=False),
        sa.Column("booking_reference", sa.String(64), nullable=True),
        sa.Column("detail", sa.String(2000), nullable=True),
        sa.CheckConstraint("area IN ('search', 'booking', 'payment', 'supplier')", name="ck_error_events_area"),
    )
    op.create_index("ix_error_events_at", "error_events", [sa.text("at DESC")])

    op.add_column("flight_pricing_rules", sa.Column("product", sa.String(10), nullable=False, server_default="flights"))
    op.add_column("flight_pricing_rules", sa.Column("channel", sa.String(5), nullable=False, server_default="both"))
    op.drop_constraint("ck_fpr_supplier", "flight_pricing_rules", type_="check")
    op.create_check_constraint("ck_fpr_supplier", "flight_pricing_rules",
                               "(product = 'flights' AND supplier IN ('southair', 'sooperfare', 'kyte'))"
                               " OR (product = 'groups' AND supplier IN ('dhillu_sahi', 'skypass', 'al_haider'))")
    op.create_check_constraint("ck_fpr_channel", "flight_pricing_rules", "channel IN ('b2c', 'b2b', 'both')")
    op.drop_index("ux_fpr_scope", table_name="flight_pricing_rules")
    op.create_index("ux_fpr_scope", "flight_pricing_rules", ["product", *_SCOPE, "channel"], unique=True)


def downgrade() -> None:
    # Rules the old code can't apply (groups, or only one channel) are removed: it would apply them to everyone.
    op.execute("DELETE FROM flight_pricing_rules WHERE product <> 'flights' OR channel <> 'both'")
    op.drop_index("ux_fpr_scope", table_name="flight_pricing_rules")
    op.create_index("ux_fpr_scope", "flight_pricing_rules", _SCOPE, unique=True)
    op.drop_constraint("ck_fpr_channel", "flight_pricing_rules", type_="check")
    op.drop_constraint("ck_fpr_supplier", "flight_pricing_rules", type_="check")
    op.create_check_constraint("ck_fpr_supplier", "flight_pricing_rules", "supplier IN ('southair', 'sooperfare', 'kyte')")
    op.drop_column("flight_pricing_rules", "channel")
    op.drop_column("flight_pricing_rules", "product")
    op.drop_table("error_events")
    op.drop_table("job_runs")
    op.execute("DELETE FROM admin_announcement_events WHERE action = 'update'")
    op.drop_constraint("ck_admin_announcement_events_action", "admin_announcement_events", type_="check")
    op.create_check_constraint("ck_admin_announcement_events_action", "admin_announcement_events", "action IN ('create', 'end', 'delete')")
    # The old code shows every announcement to staff: agency-only ones must not appear there.
    op.execute("UPDATE admin_announcements SET active = false, ended_at = coalesce(ended_at, now()) WHERE audience = 'agencies'")
    op.drop_constraint("ck_admin_announcements_audience", "admin_announcements", type_="check")
    op.drop_column("admin_announcements", "audience")
    op.drop_table("journey_reminders")
    op.drop_table("notification_settings")
