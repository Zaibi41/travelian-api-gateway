"""Guest (website) bookings and PayFast attempts (migration 0022).

A guest reaches their booking only with its reference and the private token issued when it was made; only the
token's SHA-256 is stored. PayFast payments are recorded only from a verified PayFast result, once per attempt,
in the same transaction that locks the attempt and the booking.
"""

from __future__ import annotations

import hashlib
import hmac
import secrets
from dataclasses import dataclass
from datetime import datetime, timedelta
from uuid import uuid4

from sqlalchemy import text

from app.core.test_provider import is_test_reference
from app.db import agencies
from app.db.archive import not_archived
from app.db.booking_payments import payment_status
from app.db import online_attempts
from app.db.supplier_bookings import _event

PAYFAST_LABEL = "PayFast"
ALFALAH_LABEL = "Bank Alfalah"
#: Where each online provider's payment is received, as recorded on the payment.
PROVIDER_LABELS = {"payfast": PAYFAST_LABEL, "alfalah": ALFALAH_LABEL}


def new_token() -> tuple[str, str]:
    """(token for the guest, hash to store)."""
    token = secrets.token_urlsafe(24)
    return token, token_hash(token)


def token_hash(token: str) -> str:
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


def mark_website(booking_id: str, guest_hash: str) -> None:
    with agencies.application_engine().begin() as connection:
        connection.execute(text("UPDATE bookings SET channel = 'website', guest_token_hash = :h WHERE id = :id"),
                           {"h": guest_hash, "id": booking_id})


def mark_website_reference(reference: str, guest_hash: str) -> None:
    """mark_website for any product (flight requests), by reference."""
    with agencies.application_engine().begin() as connection:
        connection.execute(text("UPDATE bookings SET channel = 'website', guest_token_hash = :h WHERE reference = :r"),
                           {"h": guest_hash, "r": reference})


def summary(reference: str) -> dict | None:
    """A website booking of any product, for the guest's view: statuses, totals, paid amount and itinerary."""
    with agencies.application_engine().begin() as connection:
        row = connection.execute(text(
            "SELECT b.id, b.reference, b.product, b.provider_id, b.pnr, b.booking_status, b.payment_status, b.issuance_status,"
            " b.hold_expires_at, b.currency, b.total_minor, b.itinerary, b.supplier_response ->> 'final_pnr' AS final_pnr,"
            " COALESCE((SELECT SUM(p.amount_minor) FROM booking_payments p WHERE p.booking_id = b.id), 0) AS paid_minor"
            " FROM bookings b WHERE b.reference = :r AND " + not_archived("b")), {"r": reference}).mappings().one_or_none()
    return dict(row) if row else None


def guest_can_open(reference: str, token: str) -> bool:
    if not token or len(token) > 200:
        return False
    with agencies.application_engine().begin() as connection:
        stored = connection.scalar(text("SELECT guest_token_hash FROM bookings WHERE reference = :r AND channel = 'website'"),
                                   {"r": reference})
    return bool(stored) and hmac.compare_digest(stored, token_hash(token))


@dataclass(frozen=True)
class Attempt:
    id: str
    booking_id: str
    reference: str
    basket_id: str
    amount_minor: int
    currency: str
    status: str
    transaction_id: str | None


def create_attempt(reference: str, basket_id: str, amount_minor: int, currency: str, card_fee_minor: int = 0,
                   provider: str = "payfast", test_money: bool = False) -> Attempt:
    """amount_minor is what the provider (PayFast, or Bank Alfalah) is charged: the amount due plus card_fee_minor
    (travelian#74). basket_id is the provider's order id for this attempt. test_money: made on a test system (the APG
    sandbox); its payment never starts or retries automatic issuing (flight_recovery, flight_payments)."""
    if is_test_reference(reference):  # travelian#380: no real payment on a test booking
        raise ValueError("A test booking can't be paid online.")
    with agencies.application_engine().begin() as connection:
        booking_id = connection.scalar(text("SELECT id FROM bookings WHERE reference = :r"), {"r": reference})
        attempt_id = str(uuid4())
        values = {"id": attempt_id, "b": booking_id, "basket": basket_id, "a": amount_minor, "c": currency, "fee": card_fee_minor}
        if provider == "payfast" and not test_money and not online_attempts.has_alfalah_columns(connection):
            # Before migration 0036 (deploy/migrate.sh runs after the deploy): a PayFast attempt, written as before.
            connection.execute(text("INSERT INTO payfast_attempts (id, booking_id, basket_id, amount_minor, currency, card_fee_minor)"
                                    " VALUES (:id, :b, :basket, :a, :c, :fee)"), values)
        else:
            connection.execute(
                text("INSERT INTO payfast_attempts (id, booking_id, basket_id, amount_minor, currency, card_fee_minor, provider, test_money)"
                     " VALUES (:id, :b, :basket, :a, :c, :fee, :p, :t)"),
                {**values, "p": provider, "t": test_money},
            )
        _event(connection, booking_id, None, "online_payment_started",
               {"provider": provider, "basket_id": basket_id, "amount_minor": amount_minor, "card_fee_minor": card_fee_minor, "currency": currency})
    return Attempt(attempt_id, booking_id, reference, basket_id, amount_minor, currency, "initiated", None)


@dataclass(frozen=True)
class Outcome:
    reference: str
    status: str  # paid | failed | already_paid | already_failed | amount_mismatch | unknown_basket
    payment_status: str | None = None
    product: str | None = None
    #: The booking's supplier: 'payment_test' (app.db.payment_tests) is never sent to one after payment.
    supplier: str | None = None


def record_result(basket_id: str, *, paid: bool, err_code: str, transaction_id: str | None, amount_minor: int | None,
                  message: str | None, source: str, now: datetime, provider: str = "payfast", test_money: bool = False,
                  paid_reopens_failed: bool = False) -> Outcome:
    """Apply one verified result (PayFast's hash-checked result, or Bank Alfalah's order status asked by the gateway).
    Idempotent: an attempt changes state once; later copies are ignored. provider must match the attempt's.
    test_money: a sandbox payment (Bank Alfalah sandbox): recorded, but flagged for staff review.
    paid_reopens_failed (Bank Alfalah): a verified "Paid" for an attempt closed as failed or dropped is still recorded
    (the bank's own status says the money was taken), with an event for staff; never the other way round."""
    with agencies.application_engine().begin() as connection:
        row = connection.execute(
            text("SELECT a.*, b.reference, b.product, b.provider_id AS booking_provider, b.total_minor, b.currency AS booking_currency, b.booking_status,"
                 " b.hold_expires_at <= :now AS hold_over"
                 " FROM payfast_attempts a JOIN bookings b ON b.id = a.booking_id WHERE a.basket_id = :basket FOR UPDATE OF a, b"),
            {"basket": basket_id, "now": now},
        ).mappings().one_or_none()
        if row is None or (row.get("provider") or "payfast") != provider:
            return Outcome("", "unknown_basket")
        reopened = paid and paid_reopens_failed and row["status"] == "failed"
        if row["status"] != "initiated" and not reopened:
            return Outcome(row["reference"], "already_paid" if row["status"] == "paid" else "already_failed")
        if reopened:
            _event(connection, row["booking_id"], None, "online_payment_reopened",
                   {"provider": provider, "basket_id": basket_id, "was": row["err_code"], "source": source})
        if not paid:
            connection.execute(text("UPDATE payfast_attempts SET status = 'failed', err_code = :e, transaction_id = :t, updated_at = now()"
                                    " WHERE id = :id"), {"e": err_code[:8], "t": transaction_id, "id": row["id"]})
            _event(connection, row["booking_id"], None, "online_payment_failed",
                   {"provider": provider, "basket_id": basket_id, "err_code": err_code[:8], "message": (message or "")[:200], "source": source})
            return Outcome(row["reference"], "failed")
        if amount_minor is not None and amount_minor != row["amount_minor"]:
            # Genuine PayFast result for a different amount than we asked: not recorded as a payment; staff check it.
            connection.execute(text("UPDATE payfast_attempts SET err_code = :e, transaction_id = :t, updated_at = now() WHERE id = :id"),
                               {"e": err_code[:8], "t": transaction_id, "id": row["id"]})
            _event(connection, row["booking_id"], None, "online_payment_needs_review",
                   {"provider": provider, "basket_id": basket_id, "reason": "amount_mismatch", "expected_minor": row["amount_minor"],
                    "reported_minor": amount_minor, "transaction_id": transaction_id, "source": source})
            return Outcome(row["reference"], "amount_mismatch")
        connection.execute(text("UPDATE payfast_attempts SET status = 'paid', err_code = :e, transaction_id = :t, updated_at = now() WHERE id = :id"),
                           {"e": err_code[:8], "t": transaction_id, "id": row["id"]})
        payment_id = str(uuid4())
        # The card fee was charged on top of the fare: the payment counts only the fare part toward the booking total,
        # and keeps the fee apart (travelian#74).
        card_fee = row["card_fee_minor"] or 0
        fare_paid = row["amount_minor"] - card_fee
        connection.execute(
            text("INSERT INTO booking_payments (id, booking_id, amount_minor, currency, method, received_into, account_id, reference,"
                 " received_at, recorded_by_user_id, card_fee_minor)"
                 " VALUES (:id, :b, :amount, :currency, :method, :into, NULL, :ref, :at, NULL, :fee)"),
            {"id": payment_id, "b": row["booking_id"], "amount": fare_paid, "currency": row["currency"],
             "method": provider, "into": PROVIDER_LABELS[provider], "ref": (transaction_id or basket_id)[:64], "at": now,
             "fee": card_fee},
        )
        paid_total = connection.scalar(text("SELECT COALESCE(SUM(amount_minor), 0) FROM booking_payments WHERE booking_id = :b"),
                                       {"b": row["booking_id"]})
        status = payment_status(paid_total, row["total_minor"])
        connection.execute(text("UPDATE bookings SET payment_status = :s, updated_at = now(), revision = revision + 1 WHERE id = :b"),
                           {"s": status, "b": row["booking_id"]})
        review = []
        if row["booking_status"] not in ("held", "pending_payment", "confirmed") or row["hold_over"]:
            review.append("paid_after_hold_ended")
        if paid_total > row["total_minor"]:
            review.append("overpaid")
        if test_money or row.get("test_money"):
            review.append("sandbox_test_money")
        _event(connection, row["booking_id"], None, "payment_recorded", {
            "amount_minor": fare_paid, "card_fee_minor": card_fee, "currency": row["currency"], "method": provider, "received_into": PROVIDER_LABELS[provider],
            "payer_reference": transaction_id or basket_id, "payment_status": status, "source": source, "needs_review": review,
        })
    return Outcome(row["reference"], "paid", status, row["product"], row["booking_provider"])


def open_attempts(provider: str, *, now: datetime, min_age_seconds: float, max_age_seconds: float, limit: int) -> list[str]:
    """Provider order ids of checkout attempts still open (initiated), started between max_age and min_age ago, oldest
    first (the re-check of Bank Alfalah orders whose result never reached us)."""
    with agencies.application_engine().begin() as connection:
        rows = connection.execute(
            text("SELECT basket_id FROM payfast_attempts WHERE provider = :p AND status = 'initiated'"
                 " AND created_at <= :young AND created_at >= :old ORDER BY created_at LIMIT :n"),
            {"p": provider, "young": now - timedelta(seconds=min_age_seconds), "old": now - timedelta(seconds=max_age_seconds), "n": limit},
        ).scalars().all()
    return list(rows)


def attempt_by_basket(basket_id: str) -> Attempt | None:
    """The checkout attempt with this provider order id (PayFast basket id, or Bank Alfalah order id)."""
    with agencies.application_engine().begin() as connection:
        row = connection.execute(
            text("SELECT a.*, b.reference FROM payfast_attempts a JOIN bookings b ON b.id = a.booking_id WHERE a.basket_id = :basket"),
            {"basket": basket_id},
        ).mappings().one_or_none()
    if row is None:
        return None
    return Attempt(row["id"], row["booking_id"], row["reference"], row["basket_id"], row["amount_minor"], row["currency"],
                   row["status"], row["transaction_id"])


def latest_attempt(reference: str) -> Attempt | None:
    with agencies.application_engine().begin() as connection:
        row = connection.execute(
            text("SELECT a.*, b.reference FROM payfast_attempts a JOIN bookings b ON b.id = a.booking_id"
                 " WHERE b.reference = :r ORDER BY a.created_at DESC LIMIT 1"), {"r": reference},
        ).mappings().one_or_none()
    if row is None:
        return None
    return Attempt(row["id"], row["booking_id"], row["reference"], row["basket_id"], row["amount_minor"], row["currency"],
                   row["status"], row["transaction_id"])


def _digits(value: str) -> str:
    return "".join(ch for ch in value if ch.isdigit())


def lookup(reference: str, contact: str, *, trusted: bool = False) -> dict | None:
    """The booking when `contact` is the email or phone it was booked with (any booking, any channel), else None.
    trusted: the caller already proved access another way (a valid signed email link), so the contact isn't checked."""
    contact = contact.strip()
    with agencies.application_engine().begin() as connection:
        row = connection.execute(
            text("SELECT b.id, b.reference, b.product, b.booking_status, b.payment_status, b.issuance_status, b.hold_expires_at,"
                 " b.currency, b.total_minor, b.pnr, b.itinerary, b.supplier_response ->> 'final_pnr' AS final_pnr,"
                 " c.email, c.phone_code, c.phone,"
                 " (SELECT COALESCE(SUM(amount_minor), 0) FROM booking_payments p WHERE p.booking_id = b.id) AS paid_minor"
                 " FROM bookings b JOIN booking_customers c ON c.booking_id = b.id WHERE b.reference = :r AND " + not_archived("b")),
            {"r": reference.strip().upper()},
        ).mappings().one_or_none()
        if row is None:
            return None
        by_email = "@" in contact and contact.lower() == (row["email"] or "").strip().lower()
        given, stored = _digits(contact), _digits(f"{row['phone_code']}{row['phone']}")
        by_phone = len(given) >= 7 and (stored.endswith(given[-10:]) or _digits(row["phone"]).endswith(given[-10:]))
        if not (trusted or by_email or by_phone):
            return None
        travelers = connection.execute(
            text("SELECT title, first_name, last_name, ticket_number FROM booking_travelers WHERE booking_id = :b ORDER BY position"),
            {"b": row["id"]},
        ).mappings().all()
    return {**dict(row), "travelers": [dict(t) for t in travelers]}
