"""Integrations > Suppliers and Payments store (migration 0046). Every change is audited."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta

from fastapi import HTTPException
from sqlalchemy import text

from app.db import agencies
from app.db.finance import Actor, audit

_LOCK = "SELECT pg_advisory_xact_lock(73411946)"
_FIELDS = ("enabled", "priority", "environment", "public_label", "category", "status")
_COLUMNS = "enabled, priority, environment, public_label, category, status"


def _defaults(code: str) -> dict:
    from app.services import suppliers as service

    return {"enabled": service.default_enabled(code), "priority": None, "environment": None, "public_label": None, "category": None,
            "status": service.default_status(code)}


def stored() -> dict[str, dict]:
    with agencies.application_engine().begin() as connection:
        rows = connection.execute(text("SELECT code, " + _COLUMNS + " FROM supplier_settings")).mappings().all()
    return {row["code"]: dict(row) for row in rows}


def health() -> dict[str, dict]:
    with agencies.application_engine().begin() as connection:
        rows = connection.execute(text("SELECT code, checked_at, ok, error_code, last_ok_at, failing_since, alerted_at FROM supplier_health")).mappings().all()
    return {row["code"]: dict(row) for row in rows}


@dataclass(frozen=True)
class HealthChange:
    """An outage to email: "failing" (failing for alert_after, no answer in between) or "recovered" (after a failing email)."""
    kind: str
    failing_since: datetime
    error_code: str | None


def save_health(code: str, ok: bool, error_code: str | None, now: datetime, alert_after: timedelta | None = None) -> HealthChange | None:
    """Save the supplier's last answer. With alert_after: also say when this answer starts or ends an outage to email.
    alerted_at makes it once per outage, whichever gateway process sees it."""
    with agencies.application_engine().begin() as connection:
        before = connection.execute(text("SELECT failing_since, alerted_at FROM supplier_health WHERE code = :c FOR UPDATE"),
                                    {"c": code}).mappings().one_or_none()
        connection.execute(text(
            "INSERT INTO supplier_health (code, checked_at, ok, error_code, last_ok_at, failing_since)"
            " VALUES (:c, :n, :ok, :e, CASE WHEN :ok THEN CAST(:n AS timestamptz) END, CASE WHEN :ok THEN NULL ELSE CAST(:n AS timestamptz) END)"
            " ON CONFLICT (code) DO UPDATE SET checked_at = :n, ok = :ok, error_code = :e,"
            " last_ok_at = CASE WHEN :ok THEN CAST(:n AS timestamptz) ELSE supplier_health.last_ok_at END,"
            " failing_since = CASE WHEN :ok THEN NULL ELSE coalesce(supplier_health.failing_since, CAST(:n AS timestamptz)) END"),
            {"c": code, "n": now, "ok": ok, "e": error_code})
        if alert_after is None:
            return None
        if ok:
            if before is None or before["alerted_at"] is None:
                return None
            connection.execute(text("UPDATE supplier_health SET alerted_at = NULL WHERE code = :c"), {"c": code})
            return HealthChange("recovered", before["failing_since"] or before["alerted_at"], None)
        row = connection.execute(text(
            "UPDATE supplier_health SET alerted_at = :n WHERE code = :c AND alerted_at IS NULL AND failing_since <= :cut"
            " RETURNING failing_since, error_code"), {"c": code, "n": now, "cut": now - alert_after}).mappings().one_or_none()
        return HealthChange("failing", row["failing_since"], row["error_code"]) if row else None


def alert_not_sent(code: str, change: HealthChange) -> None:
    """The alert's email didn't go out: undo its mark, so the supplier's next answer sends it again."""
    with agencies.application_engine().begin() as connection:
        if change.kind == "failing":
            connection.execute(text("UPDATE supplier_health SET alerted_at = NULL WHERE code = :c"), {"c": code})
        else:
            connection.execute(text("UPDATE supplier_health SET alerted_at = :at WHERE code = :c AND alerted_at IS NULL"),
                               {"c": code, "at": change.failing_since})


def _upsert(connection, viewer, code: str, values: dict) -> None:
    connection.execute(text(
        "INSERT INTO supplier_settings (code, enabled, priority, environment, public_label, category, status, updated_by_user_id)"
        " VALUES (:code, :enabled, :priority, :environment, :public_label, :category, :status, :actor)"
        " ON CONFLICT (code) DO UPDATE SET enabled=:enabled, priority=:priority, environment=:environment, public_label=:public_label,"
        " category=:category, status=:status, updated_by_user_id=:actor, updated_at=clock_timestamp()"), {**values, "code": code, "actor": viewer.user_id})


def _current(connection, code: str) -> dict:
    row = connection.execute(text("SELECT " + _COLUMNS + " FROM supplier_settings WHERE code=:c"),
                             {"c": code}).mappings().one_or_none()
    return dict(row) if row else _defaults(code)


def change(viewer, code: str, values: dict) -> None:
    """Saves the given fields of one supplier; only what really changes is written and audited."""
    with agencies.application_engine().begin() as connection:
        connection.execute(text(_LOCK))
        before = _current(connection, code)
        changed = {k: v for k, v in values.items() if k in _FIELDS and before[k] != v}
        if not changed:
            return
        _upsert(connection, viewer, code, {**before, **changed})
        action = ("supplier_turned_on" if changed["enabled"] else "supplier_turned_off") if set(changed) == {"enabled"} else "supplier_changed"
        audit(connection, Actor(viewer.user_id, viewer.role), action, "supplier", code,
              before={k: before[k] for k in changed}, after=changed)


def reorder(viewer, codes: list[str], expected: list[str]) -> None:
    """Saves the order of one product's suppliers. `expected` is the order the admin was looking at."""
    from app.services import suppliers as service

    with agencies.application_engine().begin() as connection:
        connection.execute(text(_LOCK))
        rows = {r["code"]: dict(r) for r in connection.execute(text(
            "SELECT code, " + _COLUMNS + " FROM supplier_settings")).mappings()}
        before = sorted(codes, key=lambda code: service.rank(code, rows))
        if before != expected:
            raise HTTPException(409, "The order changed meanwhile. Reload and try again.")
        if before == codes:
            return
        for place, code in enumerate(codes, start=1):
            _upsert(connection, viewer, code, {**{k: rows.get(code, _defaults(code))[k] for k in _FIELDS}, "priority": place})
        audit(connection, Actor(viewer.user_id, viewer.role), "supplier_order_changed", "supplier", service.BY_CODE[codes[0]].product,
              before={"order": before}, after={"order": codes})
