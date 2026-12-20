"""System > Settings and Logs store (migration 0047). Settings changes are audited."""

from __future__ import annotations

from datetime import date, datetime, timedelta
from typing import Any

from sqlalchemy import text

from app.core.test_provider import not_test_sql
from app.db import agencies
from app.db.finance import Actor, audit

FIELDS = ("emails", "email_enabled", "reminder_enabled", "reminder_hours", "reminder_text")
ERROR_DAYS = 90


def notification_settings() -> dict[str, Any] | None:
    with agencies.application_engine().begin() as connection:
        row = connection.execute(text("SELECT emails, email_enabled, reminder_enabled, reminder_hours, reminder_text, updated_at"
                                      " FROM notification_settings WHERE id = 1")).mappings().one_or_none()
    return {**row, "emails": list(row["emails"])} if row else None


def save_notification_settings(viewer, values: dict[str, Any], defaults: dict[str, Any]) -> None:
    """`defaults`: what applied before the first save (the server's own settings), for the audit entry."""
    with agencies.application_engine().begin() as connection:
        connection.execute(text("SELECT pg_advisory_xact_lock(73411947)"))
        row = connection.execute(text("SELECT emails, email_enabled, reminder_enabled, reminder_hours, reminder_text FROM notification_settings WHERE id = 1")).mappings().one_or_none()
        before = {k: (list(row[k]) if k == "emails" else row[k]) for k in FIELDS} if row else defaults
        changed = [k for k in FIELDS if before.get(k) != values[k]]
        if not changed:
            return
        connection.execute(text(
            "INSERT INTO notification_settings (id, emails, email_enabled, reminder_enabled, reminder_hours, reminder_text, updated_by_user_id)"
            " VALUES (1, :emails, :email_enabled, :reminder_enabled, :reminder_hours, :reminder_text, :actor)"
            " ON CONFLICT (id) DO UPDATE SET emails=:emails, email_enabled=:email_enabled, reminder_enabled=:reminder_enabled,"
            " reminder_hours=:reminder_hours, reminder_text=:reminder_text, updated_by_user_id=:actor, updated_at=clock_timestamp()"),
            {**values, "actor": viewer.user_id})
        audit(connection, Actor(viewer.user_id, viewer.role), "notification_settings_saved", "system_setting", "notifications",
              before={k: before.get(k) for k in changed}, after={k: values[k] for k in changed})


def log_action(viewer, action: str, entity_id: str, after: Any = None) -> None:
    with agencies.application_engine().begin() as connection:
        audit(connection, Actor(viewer.user_id, viewer.role), action, "system_setting", entity_id, after=after)


# ---------- jobs ----------

def record_job(job: str, at: datetime, ok: bool, message: str | None, next_run_at: datetime | None) -> None:
    with agencies.application_engine().begin() as connection:
        connection.execute(text(
            "INSERT INTO job_runs (job, last_run_at, ok, message, next_run_at) VALUES (:j, :at, :ok, :m, :n)"
            " ON CONFLICT (job) DO UPDATE SET last_run_at=:at, ok=:ok, message=:m, next_run_at=:n"),
            {"j": job, "at": at, "ok": ok, "m": (message or "")[:300] or None, "n": next_run_at})


def job_runs() -> dict[str, dict[str, Any]]:
    with agencies.application_engine().begin() as connection:
        return {r["job"]: dict(r) for r in connection.execute(text("SELECT job, last_run_at, ok, message, next_run_at FROM job_runs")).mappings()}


# ---------- errors ----------

def record_errors(rows: list[dict[str, Any]]) -> None:
    with agencies.application_engine().begin() as connection:
        for row in rows:
            connection.execute(text("INSERT INTO error_events (at, area, message, booking_reference, detail) VALUES (:at, :area, :message, :reference, :detail)"), row)
        connection.execute(text("DELETE FROM error_events WHERE at < now() - make_interval(days => :d)"), {"d": ERROR_DAYS})


def errors(*, area: str | None, start: datetime | None, end: datetime | None, limit: int, offset: int) -> tuple[list[dict[str, Any]], int]:
    where, params = ["true"], {"limit": limit, "offset": offset}
    if area:
        where.append("area = :area")
        params["area"] = area
    if start:
        where.append("at >= :start")
        params["start"] = start
    if end:
        where.append("at < :end")
        params["end"] = end
    clause = " AND ".join(where)
    with agencies.application_engine().begin() as connection:
        total = connection.scalar(text(f"SELECT count(*) FROM error_events WHERE {clause}"), params)
        rows = connection.execute(text(f"SELECT id, at, area, message, booking_reference, detail FROM error_events WHERE {clause}"
                                       " ORDER BY at DESC, id DESC LIMIT :limit OFFSET :offset"), params).mappings().all()
    return [dict(r) for r in rows], total


# ---------- safe journey reminders ----------

def reminder_candidates(today: date) -> list[dict[str, Any]]:
    """Ticketed, not test, with an email and a flight from yesterday on; the exact time is checked by the caller."""
    with agencies.application_engine().begin() as connection:
        rows = connection.execute(text(
            "SELECT b.id, b.reference, b.itinerary FROM bookings b JOIN booking_customers c ON c.booking_id = b.id"
            " WHERE b.booking_status = 'ticket_issued' AND NOT b.is_test AND coalesce(c.email, '') <> ''"
            f" AND {not_test_sql()}"
            " AND jsonb_typeof(to_jsonb(b.itinerary)) = 'array'"
            " AND EXISTS (SELECT 1 FROM jsonb_array_elements(to_jsonb(b.itinerary)) leg WHERE left(leg ->> 'departure_local', 10) BETWEEN :a AND :b)"
            " AND NOT EXISTS (SELECT 1 FROM refunds r WHERE r.booking_id = b.id AND r.status <> 'rejected')"),
            {"a": (today - timedelta(days=1)).isoformat(), "b": (today + timedelta(days=9)).isoformat()}).mappings().all()
    return [dict(r) for r in rows]


def claim_reminder(booking_id: str, departure: str) -> bool:
    """True once per booking and departure: two workers never send the same reminder."""
    with agencies.application_engine().begin() as connection:
        return connection.execute(text("INSERT INTO journey_reminders (booking_id, departure) VALUES (:b, :d) ON CONFLICT DO NOTHING RETURNING booking_id"),
                                  {"b": booking_id, "d": departure}).scalar_one_or_none() is not None


def finish_reminder(booking_id: str, departure: str, ok: bool) -> None:
    with agencies.application_engine().begin() as connection:
        connection.execute(text("UPDATE journey_reminders SET ok = :ok WHERE booking_id = :b AND departure = :d"), {"ok": ok, "b": booking_id, "d": departure})
