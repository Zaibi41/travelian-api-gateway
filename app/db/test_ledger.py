"""The test ledger (migration 0067, travelian#380): every payment and refund of a test booking, and nothing else.

Nothing here is read by a total, balance, ledger or report. The database refuses a test booking in the real money tables
(triggers of migration 0067), so a missed check elsewhere fails instead of changing real money.
"""

from __future__ import annotations

from datetime import datetime
from uuid import uuid4

from sqlalchemy import text

from app.core.test_provider import TEST_PROVIDER
from app.db import agencies

_ready = False


def ready() -> bool:
    """Migration 0067 is applied. Without it (or without a database) the test provider is not set up."""
    global _ready
    if not _ready:
        try:
            with agencies.application_engine().begin() as connection:
                _ready = bool(connection.scalar(text("SELECT to_regclass('test_ledger_entries') IS NOT NULL")))
        except Exception:  # noqa: BLE001
            return False
    return _ready


def forget() -> None:
    global _ready
    _ready = False


def paid_minor(connection, booking_id: str) -> int:
    return int(connection.scalar(text("SELECT COALESCE(SUM(amount_minor), 0) FROM test_ledger_entries WHERE booking_id = :b AND kind = 'payment'"),
                                 {"b": booking_id}))


def payment_rows(connection, booking_id: str) -> list:
    return connection.execute(text(
        "SELECT e.id, e.amount_minor, e.currency, e.method, e.received_into, e.reference, e.received_at,"
        " e.recorded_by_user_id, r.name AS recorded_by_role, e.recorded_at FROM test_ledger_entries e"
        " LEFT JOIN users u ON u.id = e.recorded_by_user_id LEFT JOIN roles r ON r.id = u.role_id"
        " WHERE e.booking_id = :b AND e.kind = 'payment' ORDER BY e.received_at, e.recorded_at"), {"b": booking_id}).mappings().all()


def add_payment(connection, booking_id: str, *, amount_minor: int, currency: str, method: str, received_into: str,
                reference: str, received_at: datetime | None, actor_user_id: str | None) -> str:
    entry_id = str(uuid4())
    connection.execute(text(
        "INSERT INTO test_ledger_entries (id, booking_id, kind, amount_minor, currency, method, received_into, reference, status,"
        " received_at, recorded_by_user_id) VALUES (:id, :b, 'payment', :a, :c, :m, :into, :ref, 'confirmed', COALESCE(:at, now()), :u)"),
        {"id": entry_id, "b": booking_id, "a": amount_minor, "c": currency, "m": method, "into": received_into, "ref": reference,
         "at": received_at, "u": actor_user_id})
    return entry_id


# ---------- refunds ----------

_REFUNDS = ("SELECT e.id, b.reference AS booking_reference, e.amount_minor, e.currency, e.method, e.status, e.reason,"
            " e.payout_reference, e.rejection_reason, e.recorded_by_user_id AS requested_by_user_id, e.recorded_at AS requested_at,"
            " e.approved_by_user_id, e.approved_at, e.paid_by_user_id, e.paid_at, e.rejected_by_user_id, e.rejected_at,"
            " NULLIF(TRIM(CONCAT(c.first_name, ' ', c.last_name)), '') AS customer_name, e.booking_id"
            " FROM test_ledger_entries e JOIN bookings b ON b.id = e.booking_id LEFT JOIN booking_customers c ON c.booking_id = b.id"
            " WHERE e.kind = 'refund'")


def refund_rows(connection, *, booking_id: str | None = None, refund_id: str | None = None, statuses: tuple[str, ...] = ()) -> list:
    where, params = "", {}
    if booking_id:
        where, params["b"] = where + " AND e.booking_id = :b", booking_id
    if refund_id:
        where, params["id"] = where + " AND e.id = :id", refund_id
    if statuses:
        where, params["s"] = where + " AND e.status = ANY(:s)", list(statuses)
    return connection.execute(text(_REFUNDS + where + " ORDER BY e.recorded_at"), params).mappings().all()


def refundable_minor(connection, booking_id: str) -> int:
    refunded = int(connection.scalar(text("SELECT COALESCE(SUM(amount_minor), 0) FROM test_ledger_entries"
                                          " WHERE booking_id = :b AND kind = 'refund' AND status <> 'rejected'"), {"b": booking_id}))
    return paid_minor(connection, booking_id) - refunded


def add_refund(connection, booking_id: str, *, amount_minor: int, currency: str, method: str, reason: str, actor_user_id: str | None) -> str:
    entry_id = str(uuid4())
    connection.execute(text(
        "INSERT INTO test_ledger_entries (id, booking_id, kind, amount_minor, currency, method, reason, status, recorded_by_user_id)"
        " VALUES (:id, :b, 'refund', :a, :c, :m, :r, 'requested', :u)"),
        {"id": entry_id, "b": booking_id, "a": amount_minor, "c": currency, "m": method, "r": reason, "u": actor_user_id})
    return entry_id


def move_refund(connection, refund_id: str, to: str, *, actor_user_id: str | None, reason: str | None,
                payout_reference: str | None, paid_at: datetime | None) -> None:
    sets = {"approved": "approved_by_user_id = :u, approved_at = clock_timestamp()",
            "rejected": "rejected_by_user_id = :u, rejected_at = clock_timestamp(), rejection_reason = :reason",
            "paid": "paid_by_user_id = :u, paid_at = :paid_at, payout_reference = :pref"}[to]
    connection.execute(text(f"UPDATE test_ledger_entries SET status = :to, {sets} WHERE id = :id"),
                       {"to": to, "u": actor_user_id, "id": refund_id, "reason": reason, "pref": payout_reference, "paid_at": paid_at})


def refunds_owed() -> list[dict]:
    """Test bookings that can't be travelled on with test money still to refund, shaped like finance_payments.refunds_due.
    Listed on the Finance work queue only: never in an overview or report figure."""
    if not ready():
        return []
    with agencies.application_engine().begin() as connection:
        rows = connection.execute(text("""
            SELECT b.reference AS booking_reference, b.pnr, b.product, b.booking_status, b.currency, true AS is_test,
                   NULLIF(TRIM(CONCAT(c.first_name, ' ', c.last_name)), '') AS customer_name,
                   b.supplier_response -> 'action_needed' ->> 'reason' AS reason, b.updated_at, b.id
            FROM bookings b LEFT JOIN booking_customers c ON c.booking_id = b.id
            WHERE b.provider_id = :p AND b.booking_status IN ('paid_not_ticketed', 'cancelled', 'expired')
              AND NOT EXISTS (SELECT 1 FROM test_ledger_entries r WHERE r.booking_id = b.id AND r.kind = 'refund'
                              AND r.status IN ('requested', 'approved'))
            ORDER BY b.updated_at DESC LIMIT 500"""), {"p": TEST_PROVIDER}).mappings().all()
        out = []
        for row in rows:
            left = refundable_minor(connection, row["id"])
            if left > 0:
                out.append({**dict(row), "paid_minor": paid_minor(connection, row["id"]), "refundable_minor": left})
    return out


def open_refunds() -> list:
    if not ready():
        return []
    with agencies.application_engine().begin() as connection:
        return refund_rows(connection, statuses=("requested", "approved"))
