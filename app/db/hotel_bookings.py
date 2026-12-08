"""Hotel bookings (migration 0050): the USD -> PKR rate, and the stay of each hotel booking.

A hotel booking is a `bookings` row (product 'hotel') with its contact in booking_customers and its stay in
booking_hotel_stays. Guests are names only (RateHawk asks for nothing else), so they are not booking_travelers rows.
book_hash, partner_order_id and supplier_order_id never leave the gateway.
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from datetime import date, datetime
from decimal import Decimal
from typing import Any
from uuid import uuid4

from sqlalchemy import text

from app.db import agencies
from app.db.finance import Actor, audit
from app.db.supplier_bookings import CustomerRecord, _event, new_reference


# ---------- the exchange rate ----------

def usd_to_pkr() -> Decimal | None:
    with agencies.application_engine().begin() as connection:
        value = connection.scalar(text("SELECT usd_to_pkr FROM hotel_settings WHERE id = 1"))
    return Decimal(value) if value is not None else None


def rate_row() -> dict | None:
    with agencies.application_engine().begin() as connection:
        row = connection.execute(text("SELECT usd_to_pkr, updated_by_user_id, updated_at FROM hotel_settings WHERE id = 1")).mappings().one_or_none()
    return dict(row) if row else None


def save_usd_to_pkr(viewer, rate: Decimal) -> None:
    with agencies.application_engine().begin() as connection:
        before = connection.scalar(text("SELECT usd_to_pkr FROM hotel_settings WHERE id = 1 FOR UPDATE"))
        if before is not None and Decimal(before) == rate:
            return
        connection.execute(text(
            "INSERT INTO hotel_settings (id, usd_to_pkr, updated_by_user_id) VALUES (1, :rate, :actor)"
            " ON CONFLICT (id) DO UPDATE SET usd_to_pkr = :rate, updated_by_user_id = :actor, updated_at = clock_timestamp()"),
            {"rate": rate, "actor": viewer.user_id})
        audit(connection, Actor(viewer.user_id, viewer.role), "hotel_exchange_rate_saved", "system_setting", "hotel_usd_to_pkr",
              before={"usd_to_pkr": str(before) if before is not None else None}, after={"usd_to_pkr": str(rate)})


# ---------- stays ----------

@dataclass(frozen=True)
class Stay:
    hotel_name: str
    address: str | None
    city: str | None
    country_code: str | None
    star_rating: int | None
    check_in: date
    check_out: date
    nights: int
    room_name: str
    board: str
    cancellation: str
    free_cancellation_until: datetime | None
    rooms: list[dict[str, Any]]  # [{"adults": n, "children_ages": [..], "guests": [{"first_name", "last_name"}]}]
    supplier_amount: Decimal
    supplier_currency: str
    exchange_rate: Decimal | None


@dataclass(frozen=True)
class StoredStay:
    booking_id: str
    reference: str
    product: str
    booking_status: str
    payment_status: str
    issuance_status: str
    total_minor: int
    currency: str
    channel: str | None
    stay: Stay
    book_hash: str | None
    partner_order_id: str | None
    supplier_order_id: str | None
    supplier_status: str | None
    customer: CustomerRecord | None
    provider: str = "ratehawk"  # ratehawk | hotelbeds (bookings.provider_id)


_STAY_COLUMNS = ("hotel_name", "address", "city", "country_code", "star_rating", "check_in", "check_out", "nights", "room_name", "board",
                 "cancellation", "free_cancellation_until", "rooms", "supplier_amount", "supplier_currency", "exchange_rate")


def create(*, status: str, currency: str, total_minor: int, cost_minor: int | None, actor_user_id: str | None, channel: str,
           customer: CustomerRecord, stay: Stay, book_hash: str | None, hold_expires_at: datetime | None, audit_details: dict[str, Any],
           reference_prefix: str = "TRV-H-", is_test: bool = False, provider: str = "ratehawk") -> str:
    """Insert a hotel booking, its contact and stay in one transaction. Returns the reference."""
    with agencies.application_engine().begin() as connection:
        booking_id, reference = str(uuid4()), new_reference(reference_prefix)
        connection.execute(
            text("INSERT INTO bookings (id, reference, product, provider_id, created_by_user_id, booking_status, payment_status, issuance_status,"
                 " hold_expires_at, currency, total_minor, supplier_cost_minor, channel, is_test)"
                 " VALUES (:id, :ref, 'hotel', :provider, :actor, :status, 'unpaid', 'not_issued', :expires, :currency, :total, :cost, :channel, :test)"),
            {"id": booking_id, "ref": reference, "provider": provider, "actor": actor_user_id, "status": status, "expires": hold_expires_at, "currency": currency,
             "total": total_minor, "cost": cost_minor, "channel": channel, "test": is_test},
        )
        connection.execute(
            text("INSERT INTO booking_customers (booking_id, first_name, last_name, phone_code, phone, email)"
                 " VALUES (:b, :first, :last, :code, :phone, :email)"),
            {"b": booking_id, "first": customer.first_name, "last": customer.last_name, "code": customer.phone_code,
             "phone": customer.phone, "email": customer.email},
        )
        values = {column: getattr(stay, column) for column in _STAY_COLUMNS}
        values["rooms"] = json.dumps(stay.rooms)
        connection.execute(
            text(f"INSERT INTO booking_hotel_stays (booking_id, {', '.join(_STAY_COLUMNS)}, book_hash)"
                 f" VALUES (:booking_id, {', '.join(':' + c if c != 'rooms' else 'CAST(:rooms AS jsonb)' for c in _STAY_COLUMNS)}, :book_hash)"),
            {**values, "booking_id": booking_id, "book_hash": book_hash},
        )
        _event(connection, booking_id, actor_user_id, "hotel_booking_created", {**audit_details, "status": status, "channel": channel,
                                                                               "rooms": len(stay.rooms)})
    return reference


def read(reference: str) -> StoredStay | None:
    with agencies.application_engine().begin() as connection:
        row = connection.execute(text(
            "SELECT b.id, b.reference, b.product, b.provider_id, b.booking_status, b.payment_status, b.issuance_status, b.total_minor, b.currency, b.channel,"
            " s.*, c.first_name AS c_first, c.last_name AS c_last, c.phone_code AS c_code, c.phone AS c_phone, c.email AS c_email"
            " FROM bookings b JOIN booking_hotel_stays s ON s.booking_id = b.id LEFT JOIN booking_customers c ON c.booking_id = b.id"
            " WHERE b.reference = :ref"), {"ref": reference}).mappings().one_or_none()
    return _stored(row) if row else None


def read_by_id(booking_id: str) -> StoredStay | None:
    with agencies.application_engine().begin() as connection:
        reference = connection.scalar(text("SELECT reference FROM bookings WHERE id = :id"), {"id": booking_id})
    return read(reference) if reference else None


def _stored(row) -> StoredStay:
    stay = Stay(**{column: row[column] for column in _STAY_COLUMNS if column != "rooms"}, rooms=list(row["rooms"] or []))
    customer = (CustomerRecord(row["c_first"], row["c_last"], row["c_code"], row["c_phone"], row["c_email"])
                if row["c_first"] is not None else None)
    return StoredStay(booking_id=row["id"], reference=row["reference"], product=row["product"], booking_status=row["booking_status"],
                      payment_status=row["payment_status"], issuance_status=row["issuance_status"], total_minor=row["total_minor"],
                      currency=row["currency"], channel=row["channel"], stay=stay, book_hash=row["book_hash"],
                      partner_order_id=row["partner_order_id"], supplier_order_id=row["supplier_order_id"],
                      supplier_status=row["supplier_status"], customer=customer, provider=row["provider_id"] or "ratehawk")


def claim_booking(reference: str, partner_order_id: str, actor: str | None, allowed: tuple[str, ...]) -> bool:
    """Mark the booking as being booked at RateHawk (issuance 'processing') once: False if it isn't in an allowed status,
    already has an order, or is already being booked (a repeat PayFast result, two staff clicks)."""
    with agencies.application_engine().begin() as connection:
        row = connection.execute(text(
            "SELECT b.id, b.booking_status, b.issuance_status, s.partner_order_id FROM bookings b JOIN booking_hotel_stays s ON s.booking_id = b.id"
            " WHERE b.reference = :ref FOR UPDATE OF b, s"), {"ref": reference}).mappings().one_or_none()
        if row is None or row["booking_status"] not in allowed or row["issuance_status"] != "not_issued" or row["partner_order_id"]:
            return False
        connection.execute(text("UPDATE bookings SET issuance_status = 'processing', updated_at = now(), revision = revision + 1 WHERE id = :id"),
                           {"id": row["id"]})
        connection.execute(text("UPDATE booking_hotel_stays SET partner_order_id = :p, supplier_status = 'started' WHERE booking_id = :id"),
                           {"p": partner_order_id, "id": row["id"]})
        _event(connection, row["id"], actor, "hotel_booking_started", {})
    return True


def set_result(reference: str, *, booking_status: str | None, issuance_status: str, supplier_status: str, actor: str | None,
               action: str, details: dict[str, Any], supplier_order_id: str | None = None, cost_minor: int | None = None) -> None:
    with agencies.application_engine().begin() as connection:
        booking_id = connection.scalar(text("SELECT id FROM bookings WHERE reference = :ref FOR UPDATE"), {"ref": reference})
        if booking_id is None:
            return
        sets, params = ["issuance_status = :i", "updated_at = now()", "revision = revision + 1"], {"i": issuance_status, "id": booking_id}
        if booking_status:
            sets.append("booking_status = :b")
            params["b"] = booking_status
        if cost_minor is not None:
            sets.append("supplier_cost_minor = :cost")
            params["cost"] = cost_minor
        connection.execute(text(f"UPDATE bookings SET {', '.join(sets)} WHERE id = :id"), params)
        connection.execute(text("UPDATE booking_hotel_stays SET supplier_status = :s, supplier_order_id = COALESCE(:o, supplier_order_id)"
                                " WHERE booking_id = :id"), {"s": supplier_status, "o": supplier_order_id, "id": booking_id})
        _event(connection, booking_id, actor, action, details)


def processing_references() -> list[str]:
    """Hotel bookings still being confirmed at RateHawk (for the recheck after a restart)."""
    with agencies.application_engine().begin() as connection:
        return list(connection.scalars(text("SELECT b.reference FROM bookings b JOIN booking_hotel_stays s ON s.booking_id = b.id"
                                             " WHERE b.product = 'hotel' AND b.issuance_status IN ('processing', 'unknown')"
                                             " AND s.partner_order_id IS NOT NULL")))
