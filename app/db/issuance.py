"""Issuance state for a booking (migration 0014). Every change locks the booking row and checks
the current issuance status in the same transaction, so two clicks can never both start a
ticketing call: the first moves the booking to 'processing', the second is refused.

Every step writes a booking_events entry. Ticket numbers are stored per traveler.
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass, replace
from datetime import datetime
from typing import Any

from sqlalchemy import text

from app.core.test_provider import TEST_PROVIDER
from app.db import agencies, finance, online_attempts, test_ledger, ticket_records
from app.db.supplier_bookings import _event

#: Statuses from which an approver may start issuing.
ISSUABLE = ("not_issued", "requested")


class IssuanceRefused(Exception):
    def __init__(self, status: int, message: str, code: str | None = None, **extra):
        super().__init__(message)
        self.status = status
        self.message = message
        self.code = code
        self.extra = extra


@dataclass(frozen=True)
class Target:
    id: str
    reference: str
    pnr: str | None
    provider: str | None
    product: str
    booking_status: str
    issuance_status: str
    hold_expires_at: datetime | None
    currency: str
    total_minor: int
    supplier_cost_minor: int | None
    supplier_ref: str | None
    paid_minor: int
    traveler_types: list[tuple[int, str]]  # (position, passenger type) in booking order
    test_booking: bool = False  # marked as a test, or a passenger is named TEST: never issued
    test_money: bool = False  # paid online on a test system (the Bank Alfalah sandbox): never issued automatically
    shortfall_minor: int = 0  # D57: accepted as not received (discount, goodwill, channel rate), with a reason
    sandbox: bool = False  # booked on Kyte's sandbox: a test ticket, never a real one (no customer payment, no supplier charge)
    kyte_transaction: str | None = None  # Kyte's shopping flow id, kept for its later calls
    kyte_payer: str | None = None  # Kyte's id of the lead passenger


def _load(connection, reference: str, lock: bool) -> Target:
    row = connection.execute(
        text("SELECT id, reference, pnr, provider_id, product, booking_status, issuance_status, hold_expires_at, currency, total_minor,"
             " supplier_cost_minor, supplier_ref, is_test, COALESCE(supplier_response ->> 'sandbox', 'false') = 'true' AS sandbox,"
             " supplier_response ->> 'transaction_id' AS kyte_transaction, supplier_response ->> 'payer_id' AS kyte_payer FROM bookings WHERE reference = :r" + (" FOR UPDATE" if lock else "")),
        {"r": reference},
    ).mappings().one_or_none()
    if row is None:
        raise IssuanceRefused(404, "Booking not found.")
    paid = connection.scalar(text("SELECT COALESCE(SUM(amount_minor), 0) FROM booking_payments WHERE booking_id = :b"), {"b": row["id"]})
    travelers = connection.execute(
        text("SELECT position, passenger_type, first_name, last_name FROM booking_travelers WHERE booking_id = :b ORDER BY position"),
        {"b": row["id"]},
    ).all()
    test = bool(row["is_test"]) or any(is_test_name(t.first_name) or is_test_name(t.last_name) for t in travelers)
    if row["provider_id"] == TEST_PROVIDER:
        # travelian#380: paid in the test ledger, and a passenger named TEST is normal (nothing reaches an airline).
        paid, test = test_ledger.paid_minor(connection, row["id"]), bool(row["is_test"])
    test_money = online_attempts.has_alfalah_columns(connection) and bool(connection.scalar(
        text("SELECT EXISTS (SELECT 1 FROM payfast_attempts WHERE booking_id = :b AND status = 'paid' AND test_money)"), {"b": row["id"]}))
    shortfall = int(connection.scalar(text("SELECT COALESCE(SUM(amount_minor), 0) FROM booking_payment_shortfalls WHERE booking_id = :b"),
                                      {"b": row["id"]}) or 0) if online_attempts.has_finance_ops(connection) else 0
    return Target(row["id"], row["reference"], row["pnr"], row["provider_id"], row["product"], row["booking_status"], row["issuance_status"],
                  row["hold_expires_at"], row["currency"], row["total_minor"], row["supplier_cost_minor"], row["supplier_ref"], paid,
                  [(t.position, t.passenger_type) for t in travelers], test, test_money, shortfall, bool(row["sandbox"]), row["kyte_transaction"], row["kyte_payer"])


def is_test_name(name: str | None) -> bool:
    """A passenger name containing the word TEST (any case): "TEST", "Test Passenger", "Ali TEST"."""
    return bool(name) and re.search(r"(?<![a-z])test(?![a-z])", name, re.IGNORECASE) is not None


TEST_BOOKING = "This booking is set to \"Do not issue\" (a traveler is named \"Test\", or staff marked it), so it can't be issued."


def cost_known(reference: str) -> bool:
    """The booking has a supplier cost: its own, the supplier billable amount, or a recorded charge (otherwise its profit
    isn't known)."""
    with agencies.application_engine().begin() as connection:
        billable = " OR EXISTS (SELECT 1 FROM booking_supplier_billing g WHERE g.booking_id = b.id AND g.billable_minor IS NOT NULL)" \
            if online_attempts.has_finance_ops(connection) else ""
        return bool(connection.scalar(text(
            "SELECT 1 FROM bookings b WHERE b.reference = :r AND ((b.cost_known AND b.supplier_cost_minor IS NOT NULL"
            " AND NOT (b.import_source IS NOT NULL AND b.supplier_cost_minor = b.total_minor))"
            f" OR EXISTS (SELECT 1 FROM supplier_charges s WHERE s.booking_id = b.id AND s.source NOT IN {finance.SERVICING_SQL}){billable})"),
            {"r": reference}))


def load(reference: str) -> Target:
    with agencies.application_engine().begin() as connection:
        return _load(connection, reference, lock=False)


HOLD_EXPIRED = "The hold has expired."
HOLD_ENDING = "The hold has expired or is about to expire."
NOT_HELD = "The booking isn't on hold."
#: Statuses that mean the hold ran out (flight expiry job: expired, or paid_not_ticketed when money was recorded).
HOLD_RAN_OUT = ("expired", "paid_not_ticketed")


def hold_blocker(target: Target, now: datetime, margin_seconds: int) -> str | None:
    """The one hold reason for this booking, or None while the hold is valid (gateway#44: an expired booking used to get
    both "isn't on hold" and "has expired", next to an unrelated ticketing notice)."""
    ending = target.hold_expires_at is None or (target.hold_expires_at - now).total_seconds() <= margin_seconds
    if target.booking_status in HOLD_RAN_OUT or (target.booking_status not in ("held", "cancelled") and ending):
        return HOLD_EXPIRED
    if target.booking_status != "held":
        return NOT_HELD
    return HOLD_ENDING if ending else None


def blockers(target: Target, now: datetime, margin_seconds: int, products: tuple[str, ...] = ("flight",)) -> list[str]:
    """Why this booking can't be issued now (empty when it can). Same rules for request and issue.
    `products`: the products the caller's issuing path handles (Southair: flight; Group Ticketing: group)."""
    if target.provider == "kyte":
        margin_seconds = 0  # some of its airlines hold for minutes only; a payment after the limit is refused, not charged
    if target.sandbox and target.provider == "kyte":  # a sandbox booking takes no customer payment
        hold = hold_blocker(target, now, margin_seconds)
        return ([] if target.supplier_ref else ["This booking has no supplier hold to issue."]) + ([hold] if hold else [])
    reasons = [TEST_BOOKING] if target.test_booking else []
    if target.product not in products or not (target.pnr or target.provider == "kyte") or not target.supplier_ref:  # Kyte: no PNR until issued
        reasons.append("This booking has no supplier hold to issue.")
    hold = hold_blocker(target, now, margin_seconds)
    if hold:
        reasons.append(hold)
    if target.paid_minor + target.shortfall_minor < target.total_minor:
        # D57: a difference accepted with a reason (Payments tab) counts; nothing else does.
        reasons.append("Full payment isn't recorded yet.")
    return reasons


def _refuse_by_status(status: str) -> None:
    if status == "processing":
        raise IssuanceRefused(409, "Issuing is already in progress for this booking.")
    if status == "issued":
        raise IssuanceRefused(409, "This booking is already issued.")
    if status == "unknown":
        raise IssuanceRefused(409, "The issuance status is unknown. Verify it with the supplier or resolve it before issuing again.")


def request(reference: str, actor: str, now: datetime, margin_seconds: int, note: str | None) -> Target:
    with agencies.application_engine().begin() as connection:
        target = _load(connection, reference, lock=True)
        _refuse_by_status(target.issuance_status)
        if target.issuance_status == "requested":
            raise IssuanceRefused(409, "Issuance is already requested for this booking.")
        reasons = blockers(target, now, margin_seconds)
        if reasons:
            raise IssuanceRefused(409, " ".join(reasons))
        _set(connection, target.id, "requested")
        _event(connection, target.id, actor, "issuance_requested", {"pnr": target.pnr, **({"note": note} if note else {})})
    return target


def claim(reference: str, actor: str, now: datetime, margin_seconds: int, products: tuple[str, ...] = ("flight",)) -> Target:
    """Move to 'processing' (the only way a ticketing call may start). Returns the target as it was."""
    with agencies.application_engine().begin() as connection:
        target = _load(connection, reference, lock=True)
        _refuse_by_status(target.issuance_status)
        reasons = blockers(target, now, margin_seconds, products)
        if reasons:
            raise IssuanceRefused(409, " ".join(reasons))
        _set(connection, target.id, "processing")
        _event(connection, target.id, actor, "issuance_started", {"pnr": target.pnr, "previous_status": target.issuance_status})
    return target


def _set(connection, booking_id: str, status: str, extra: str = "", params: dict[str, Any] | None = None) -> None:
    connection.execute(
        text(f"UPDATE bookings SET issuance_status = :s{extra}, updated_at = now(), revision = revision + 1 WHERE id = :b"),
        {"s": status, "b": booking_id, **(params or {})},
    )


def _store_response(response: dict[str, Any] | None) -> tuple[str, dict[str, Any]]:
    if response is None:
        return "", {}
    return (", supplier_response = COALESCE(supplier_response, '{}'::jsonb) || jsonb_build_object('ticketing', CAST(:response AS jsonb))",
            {"response": json.dumps(response, default=str)})


def update_cost(target: Target, actor: str, cost_minor: int) -> Target:
    """The airline's new total, confirmed by the issuer: the booking's supplier cost becomes it, and each traveler's
    share keeps its passenger type's proportion (adult, child and infant costs differ), summing exactly to it.
    The selling total doesn't change. Logged."""
    from app.services.pricing import scale

    with agencies.application_engine().begin() as connection:
        connection.execute(text("UPDATE bookings SET supplier_cost_minor = :c, updated_at = now(), revision = revision + 1 WHERE id = :b"),
                           {"c": cost_minor, "b": target.id})
        rows = connection.execute(text("SELECT id, cost_minor FROM booking_travelers WHERE booking_id = :b ORDER BY position"),
                                  {"b": target.id}).all()
        for (traveler_id, _), cost in zip(rows, scale([previous for _, previous in rows], cost_minor)):
            connection.execute(text("UPDATE booking_travelers SET cost_minor = :c WHERE id = :t"), {"c": cost, "t": traveler_id})
        _event(connection, target.id, actor, "supplier_cost_changed",
               {"amount_minor": cost_minor, "previous_amount_minor": target.supplier_cost_minor, "currency": target.currency})
    return replace(target, supplier_cost_minor=cost_minor)


def release(target: Target, actor: str, status: str, action: str, details: dict[str, Any], response: dict[str, Any] | None = None) -> None:
    """Leave 'processing' without a ticket: back to a retryable status (supplier confirmed nothing
    was issued, or nothing was sent) or 'unknown'."""
    with agencies.application_engine().begin() as connection:
        current = connection.scalar(text("SELECT issuance_status FROM bookings WHERE id = :b FOR UPDATE"), {"b": target.id})
        if current != "processing":
            raise IssuanceRefused(409, "The issuance changed meanwhile.")
        extra, params = _store_response(response)
        _set(connection, target.id, status, extra, params)
        _event(connection, target.id, actor, action, details)


def mark_issued(target: Target, actor: str, tickets: dict[int, str], action: str, details: dict[str, Any],
                response: dict[str, Any] | None = None, expected: tuple[str, ...] = ("processing",), pnr: str | None = None) -> None:
    with agencies.application_engine().begin() as connection:
        current = connection.scalar(text("SELECT issuance_status FROM bookings WHERE id = :b FOR UPDATE"), {"b": target.id})
        if current not in expected:
            raise IssuanceRefused(409, "The issuance changed meanwhile.")
        extra, params = _store_response(response)
        if pnr:
            extra, params = extra + ", pnr = :pnr", {**params, "pnr": pnr}
        _set(connection, target.id, "issued", ", booking_status = 'ticket_issued'" + extra, params)
        for position, number in tickets.items():
            connection.execute(text("UPDATE booking_travelers SET ticket_number = :t WHERE booking_id = :b AND position = :p"),
                               {"t": number, "b": target.id, "p": position})
        ticket_records.stamp_issued(connection, target.id, actor, action)
        _event(connection, target.id, actor, action, {**details, "tickets": len(tickets)})
        if not target.sandbox:  # a test ticket costs nothing
            finance.record_issue_charges(connection, target.id, actor)  # travelian#91: the actual supplier charge per ticket


#: Audit actions that end an issuing attempt or a check (newest one = what the admin shows as the last attempt).
ATTEMPT_ACTIONS = ("issuance_aborted", "issuance_failed", "issuance_unknown", "issuance_issued", "issuance_found_issued",
                   "issuance_verified", "issuance_resolved", "issuance_checked")


def last_attempt(booking_id: str) -> tuple[str, dict[str, Any], datetime] | None:
    """The newest issuing attempt or check for this booking: (action, details, when)."""
    with agencies.application_engine().begin() as connection:
        row = connection.execute(
            text("SELECT action, details, created_at FROM booking_events WHERE booking_id = :b AND action = ANY(:a)"
                 " ORDER BY created_at DESC, id DESC LIMIT 1"), {"b": booking_id, "a": list(ATTEMPT_ACTIONS)},
        ).one_or_none()
    return (row.action, row.details if isinstance(row.details, dict) else json.loads(row.details or "{}"), row.created_at) if row else None


def log_check(target: Target, actor: str, details: dict[str, Any]) -> None:
    """A read-only check with the supplier that changed nothing (audit only)."""
    with agencies.application_engine().begin() as connection:
        _event(connection, target.id, actor, "issuance_checked", details)


def mark_unknown(target: Target, actor: str, details: dict[str, Any], expected: tuple[str, ...]) -> None:
    """A check found the supplier's PNR unclear after a failed attempt: block issuing until it is verified or resolved."""
    with agencies.application_engine().begin() as connection:
        current = connection.scalar(text("SELECT issuance_status FROM bookings WHERE id = :b FOR UPDATE"), {"b": target.id})
        if current not in expected:
            raise IssuanceRefused(409, "The issuance changed meanwhile.")
        _set(connection, target.id, "unknown")
        _event(connection, target.id, actor, "issuance_unknown", details)


def resolve_not_issued(target: Target, actor: str, action: str, details: dict[str, Any], expected: tuple[str, ...] = ("unknown",)) -> None:
    with agencies.application_engine().begin() as connection:
        current = connection.scalar(text("SELECT issuance_status FROM bookings WHERE id = :b FOR UPDATE"), {"b": target.id})
        if current not in expected:
            raise IssuanceRefused(409, "The issuance changed meanwhile.")
        _set(connection, target.id, "not_issued")
        _event(connection, target.id, actor, action, details)
