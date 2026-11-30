"""Integrations > Suppliers and Payments store (migration 0046). Every change is audited."""

from __future__ import annotations

from datetime import datetime

from fastapi import HTTPException
from sqlalchemy import text

from app.db import agencies
from app.db.finance import Actor, audit

_LOCK = "SELECT pg_advisory_xact_lock(73411946)"
_FIELDS = ("enabled", "priority", "environment", "public_label", "category")
_DEFAULTS = {"enabled": True, "priority": None, "environment": None, "public_label": None, "category": None}


def stored() -> dict[str, dict]:
    with agencies.application_engine().begin() as connection:
        rows = connection.execute(text("SELECT code, enabled, priority, environment, public_label, category FROM supplier_settings")).mappings().all()
    return {row["code"]: dict(row) for row in rows}


def health() -> dict[str, dict]:
    with agencies.application_engine().begin() as connection:
        rows = connection.execute(text("SELECT code, checked_at, ok, error_code, last_ok_at, failing_since FROM supplier_health")).mappings().all()
    return {row["code"]: dict(row) for row in rows}


def save_health(code: str, ok: bool, error_code: str | None, now: datetime) -> None:
    with agencies.application_engine().begin() as connection:
        connection.execute(text(
            "INSERT INTO supplier_health (code, checked_at, ok, error_code, last_ok_at, failing_since)"
            " VALUES (:c, :n, :ok, :e, CASE WHEN :ok THEN CAST(:n AS timestamptz) END, CASE WHEN :ok THEN NULL ELSE CAST(:n AS timestamptz) END)"
            " ON CONFLICT (code) DO UPDATE SET checked_at = :n, ok = :ok, error_code = :e,"
            " last_ok_at = CASE WHEN :ok THEN CAST(:n AS timestamptz) ELSE supplier_health.last_ok_at END,"
            " failing_since = CASE WHEN :ok THEN NULL ELSE coalesce(supplier_health.failing_since, CAST(:n AS timestamptz)) END"),
            {"c": code, "n": now, "ok": ok, "e": error_code})


def _upsert(connection, viewer, code: str, values: dict) -> None:
    connection.execute(text(
        "INSERT INTO supplier_settings (code, enabled, priority, environment, public_label, category, updated_by_user_id)"
        " VALUES (:code, :enabled, :priority, :environment, :public_label, :category, :actor)"
        " ON CONFLICT (code) DO UPDATE SET enabled=:enabled, priority=:priority, environment=:environment, public_label=:public_label,"
        " category=:category, updated_by_user_id=:actor, updated_at=clock_timestamp()"), {**values, "code": code, "actor": viewer.user_id})


def _current(connection, code: str) -> dict:
    row = connection.execute(text("SELECT enabled, priority, environment, public_label, category FROM supplier_settings WHERE code=:c"),
                             {"c": code}).mappings().one_or_none()
    return dict(row) if row else dict(_DEFAULTS)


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
            "SELECT code, enabled, priority, environment, public_label, category FROM supplier_settings")).mappings()}
        before = sorted(codes, key=lambda code: service.rank(code, rows))
        if before != expected:
            raise HTTPException(409, "The order changed meanwhile. Reload and try again.")
        if before == codes:
            return
        for place, code in enumerate(codes, start=1):
            _upsert(connection, viewer, code, {**{k: rows.get(code, _DEFAULTS)[k] for k in _FIELDS}, "priority": place})
        audit(connection, Actor(viewer.user_id, viewer.role), "supplier_order_changed", "supplier", service.BY_CODE[codes[0]].product,
              before={"order": before}, after={"order": codes})
