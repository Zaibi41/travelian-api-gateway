"""Gateway-owned bookings (table `bookings`, migration 0008). Read access for
the Admin Dashboard. Booking creation through the gateway is not built yet."""

from __future__ import annotations

import logging
from dataclasses import dataclass
from datetime import date, datetime

from fastapi import HTTPException
from sqlalchemy import text
from sqlalchemy.exc import SQLAlchemyError

from app.core.test_provider import TEST_PROVIDER, not_test_sql
from app.db import agencies
from app.db.archive import not_archived

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class BookingRow:
    """Fields the dashboard needs. The customer's name only; never traveler identity or contact details."""

    booking_id: str
    pnr: str | None
    product: str
    provider: str | None
    status: str
    payment_status: str | None
    ticket_status: str | None
    created_at: datetime | None
    hold_expires_at: datetime | None
    currency: str | None
    total_minor: int | None
    supplier_cost_minor: int | None
    #: Set on rows loaded by a one-time import (e.g. "legacy_test_csv"); None for real bookings.
    import_source: str | None = None
    agency_id: str | None = None
    agency_name: str | None = None
    updated_at: datetime | None = None
    #: The booking's customer (payer and contact), when one was saved (migration 0011).
    customer_name: str | None = None
    #: The flights as held (migration 0018); None for bookings held before it.
    itinerary: list[dict] | None = None
    #: Group bookings: the airline's final PNR, recorded by staff after payment.
    final_pnr: str | None = None
    #: False for bookings whose cost was filled in as the selling price (migration 0028): profit "not known".
    cost_known: bool = True
    #: Group bookings: seats taken (travelers other than infants). None for other products.
    seats: int | None = None
    #: The name of the user who made the booking; None for a website booking by a customer.
    created_by_name: str | None = None
    #: Who made the booking, for the back office's "Created by" filter (gateway#91): the user and their sign-in email.
    created_by_user_id: str | None = None
    created_by_email: str | None = None
    #: Ticket Sale Entries only (they have no itinerary): the flight as entered, for the Bookings flight filters.
    sale_airline: str | None = None
    sale_route: str | None = None
    sale_travel_date: date | None = None
    sale_return: bool | None = None
    #: A Ticket Sale Entry counted with the bookings (issue 320): the money received on it ("TSE-N" rows only; None for bookings).
    ticket_sale_received_minor: int | None = None
    #: The price as booked (migration 0088, gateway#102); None for bookings made before it.
    fare_breakdown: dict | None = None
    #: gateway#92: "own_airline_id" or "supplier" (migration 0090); None when not known. Supplier names permission only.
    source_type: str | None = None
    #: gateway#92: the supplier's own record shows the current reservation cancelled.
    supplier_cancelled: bool = False

    @property
    def is_test(self) -> bool:
        """A booking of the Travelian Test provider (travelian#380): never in a total, ledger or report."""
        return self.provider == TEST_PROVIDER

    @property
    def is_ticket_sale(self) -> bool:
        return self.ticket_sale_received_minor is not None


_SELECT = text(
    """SELECT b.reference, b.pnr, b.product, b.provider_id, b.booking_status, b.payment_status,
           b.issuance_status, b.created_at, b.hold_expires_at, b.currency, b.total_minor,
           b.supplier_cost_minor, b.import_source, b.agency_id, a.name AS agency_name, b.updated_at,
           NULLIF(TRIM(CONCAT(c.first_name, ' ', c.last_name)), '') AS customer_name, b.itinerary,
           b.supplier_response ->> 'final_pnr' AS final_pnr, b.cost_known,
           to_jsonb(b) -> 'fare_breakdown' AS fare_breakdown,  -- readable before migration 0088 too
           NULLIF(TRIM(u.display_name), '') AS created_by_name, b.created_by_user_id, u.email AS created_by_email,
           CASE WHEN b.product = 'group' THEN NULLIF((SELECT COUNT(*) FROM booking_travelers t
                WHERE t.booking_id = b.id AND t.passenger_type <> 'INF'), 0) END AS seats,
           to_jsonb(b) ->> 'source_type' AS source_type,
           (b.supplier_response #>> '{supplier_amounts,cancel_status}' = '1' OR (
               SELECT e.action FROM booking_events e WHERE e.booking_id = b.id
                  AND e.action IN ('supplier_cancelled', 'supplier_cancel_confirmed', 'rehold_created')
                ORDER BY e.created_at DESC LIMIT 1) <> 'rehold_created') AS supplier_cancelled
       FROM bookings b LEFT JOIN agencies a ON a.id = b.agency_id
       LEFT JOIN users u ON u.id = b.created_by_user_id
       LEFT JOIN booking_customers c ON c.booking_id = b.id
       WHERE b.booking_status NOT IN ('hold_pending', 'hold_failed')"""
    + " AND " + not_archived("b")
)


def _error_type(error: Exception) -> str:
    """Error type only (e.g. "ProgrammingError/UndefinedTable"); never messages or data."""
    original = getattr(error, "orig", None)
    return f"{type(error).__name__}/{type(original).__name__}" if original is not None else type(error).__name__


def read_booking(reference: str) -> BookingRow | None:
    """One booking, as list_dashboard_bookings() reads it (the website's itinerary PDF)."""
    try:
        with agencies.application_engine().begin() as connection:
            row = connection.execute(text(_SELECT.text + " AND b.reference = :ref"), {"ref": reference}).mappings().first()
    except HTTPException:
        raise BookingsUnavailable() from None
    except SQLAlchemyError as error:
        logger.warning("Booking read failed: %s", _error_type(error))
        raise BookingsUnavailable() from None
    return _row(row) if row is not None else None


def _row(row) -> BookingRow:
    return BookingRow(
        booking_id=row["reference"], pnr=row["pnr"], product=row["product"], provider=row["provider_id"],
        status=row["booking_status"], payment_status=row["payment_status"], ticket_status=row["issuance_status"],
        created_at=row["created_at"], hold_expires_at=row["hold_expires_at"], currency=row["currency"],
        total_minor=row["total_minor"], supplier_cost_minor=row["supplier_cost_minor"],
        import_source=row["import_source"], agency_id=row["agency_id"],
        agency_name=row["agency_name"], updated_at=row["updated_at"], customer_name=row["customer_name"],
        itinerary=row["itinerary"] if isinstance(row["itinerary"], list) else None, seats=row.get("seats"), final_pnr=row.get("final_pnr") or None,
        cost_known=row.get("cost_known", True) is not False, created_by_name=row.get("created_by_name"),
        created_by_user_id=row.get("created_by_user_id"), created_by_email=row.get("created_by_email"),
        fare_breakdown=row.get("fare_breakdown") or None,
        source_type=row.get("source_type"), supplier_cancelled=bool(row.get("supplier_cancelled")),
    )


_AGENCY_SCOPE = """ AND (b.agency_id = :agency_id OR (b.agency_id IS NULL AND b.created_by_user_id IN (
           SELECT user_id FROM agency_cognito_assignments WHERE agency_id = :agency_id)))"""


def list_agency_dashboard_bookings(agency_id: str) -> list[BookingRow]:
    """One agency's bookings: made by any user assigned to it, or stamped with its agency_id."""
    try:
        with agencies.application_engine().begin() as connection:
            rows = connection.execute(text(_SELECT.text + _AGENCY_SCOPE), {"agency_id": agency_id}).mappings().all()
    except HTTPException:
        raise BookingsUnavailable() from None
    except SQLAlchemyError as error:
        logger.warning("Agency bookings read failed: %s", _error_type(error))
        raise BookingsUnavailable() from None
    return [_row(row) for row in rows]


def agency_owns(reference: str, agency_id: str) -> bool:
    """The booking belongs to this agency (same rule as the agency lists: stamped with it, or made by one of its users)."""
    with agencies.application_engine().begin() as connection:
        return connection.execute(text("SELECT 1 FROM bookings b WHERE b.reference = :ref AND " + not_archived("b") + _AGENCY_SCOPE), {"ref": reference, "agency_id": agency_id}).first() is not None


def stamp_agency(reference: str, agency_id: str) -> None:
    """Record which agency a booking was made for (set once, from the verified caller; never from the request)."""
    with agencies.application_engine().begin() as connection:
        connection.execute(text("UPDATE bookings SET agency_id = :agency WHERE reference = :ref AND agency_id IS NULL"),
                           {"agency": agency_id, "ref": reference})


def list_dashboard_bookings() -> list[BookingRow]:
    try:
        # agencies.application_engine is resolved at call time (tests patch it).
        with agencies.application_engine().begin() as connection:
            rows = connection.execute(_SELECT).mappings().all()
    except HTTPException:
        logger.warning("Bookings read failed: database not configured")
        raise BookingsUnavailable() from None
    except SQLAlchemyError as error:
        logger.warning("Bookings read failed: %s", _error_type(error))
        raise BookingsUnavailable() from None
    return [_row(row) for row in rows]


class BookingsUnavailable(Exception):
    """The bookings database could not be read."""


@dataclass(frozen=True)
class ActivityRow:
    """One booking event for the dashboard's Recent activity (gateway#87): what, when, who, which booking. Never its details."""

    action: str
    at: datetime
    booking_id: str
    product: str
    actor_user_id: str | None
    actor_role: str | None


def recent_activity(limit: int, include_unrecorded: bool) -> list[ActivityRow]:
    """The latest booking events across bookings, newest first. A supplier hold Travelian couldn't record
    ('hold_unrecorded') only reaches viewers with supplier access, as on Bookings."""
    try:
        with agencies.application_engine().begin() as connection:
            rows = connection.execute(text(
                "SELECT e.action, e.created_at, b.reference, b.product, e.actor_user_id, r.name AS actor_role FROM booking_events e"
                " JOIN bookings b ON b.id = e.booking_id LEFT JOIN users u ON u.id = e.actor_user_id LEFT JOIN roles r ON r.id = u.role_id"
                " WHERE b.product IN ('flight', 'group', 'hotel', 'umrah') AND (:all OR b.booking_status <> 'hold_unrecorded')"
                f" AND {not_test_sql()}"
                " ORDER BY e.created_at DESC, e.id DESC LIMIT :limit"), {"limit": limit, "all": include_unrecorded}).mappings().all()
    except HTTPException:
        raise BookingsUnavailable() from None
    except SQLAlchemyError as error:
        logger.warning("Recent activity read failed: %s", _error_type(error))
        raise BookingsUnavailable() from None
    return [ActivityRow(r["action"], r["created_at"], r["reference"], r["product"], r["actor_user_id"], r["actor_role"]) for r in rows]
