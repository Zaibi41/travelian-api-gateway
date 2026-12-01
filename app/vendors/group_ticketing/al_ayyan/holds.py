"""Al Ayyan seat holds through BookGroup.

POST /api/AgentApi/BookGroup {bookingId, passengers: [{ticketType, passengerTitle, passengerFirstName, passengerLastName,
passengerDOB, docNumber, documentIssue, documentExpiry}]} (without documentIssue: HTTP 400 "Please enter a valid Date."). Read live on the test system on 2 December 2026: HTTP 200 {"Message": "Booking
placed on hold successfully", "SaleReferenceKey", "PNRNo", "BookingId", "PassengersCount", "Status": "On_Hold", "ExpiryTime":
"2026-12-02 02:57:17"} (Pakistan time, one hour later); the group's AvailableSeats dropped by one. There is no release or
cancel call: nothing is sent when our hold ends. Booking is never retried: a timeout may have held the seats.
"""

from __future__ import annotations

import logging
from datetime import date, datetime, timedelta, timezone
from typing import Any
from zoneinfo import ZoneInfo

import httpx

from app.core.config import settings
from app.schemas.group_ticketing import GroupTicket
from app.schemas.live_flights import HoldContact, HoldPassenger
from app.services.group_ticketing_view import GroupMoney, supplier_cost
from app.vendors.group_ticketing.al_ayyan import inventory
from app.vendors.group_ticketing.al_ayyan.inventory import AlAyyanError, is_configured  # noqa: F401 - is_configured is used by group_holds
from app.vendors.group_ticketing.al_haider.holds import missing_traveler_details

logger = logging.getLogger(__name__)
TITLES = {"MR": "Mr", "MRS": "Mrs", "MISS": "Miss"}
REFUSED = {"upstream_http_400", "upstream_http_404", "upstream_http_409", "upstream_http_422"}
SUPPLIER_TIME_ZONE = ZoneInfo("Asia/Karachi")
EXPIRY_MIN, EXPIRY_MAX = timedelta(minutes=5), timedelta(hours=24)
ANSWER_KEYS = ("SaleReferenceKey", "PNRNo", "BookingId", "PassengersCount", "Status", "ExpiryTime")


def booking_payload(ticket: GroupTicket, passengers: list[HoldPassenger]) -> dict[str, Any]:
    if not ticket.supplier_group_id:
        raise ValueError("the listing gave no id for this fare")
    if any(p.type != "ADT" for p in passengers):
        raise ValueError("Al Ayyan holds are for adults only")
    if any(p.title not in TITLES or p.date_of_birth is None or not p.document_number or p.document_expiry is None
           or p.document_issue_date is None for p in passengers):
        raise ValueError("every traveler needs a title, date of birth, passport number, issue date and expiry")
    return {"bookingId": ticket.supplier_group_id, "passengers": [{
        "ticketType": "Adult", "passengerTitle": TITLES[p.title], "passengerFirstName": p.first_name, "passengerLastName": p.last_name,
        "passengerDOB": p.date_of_birth.isoformat(), "docNumber": p.document_number, "documentIssue": p.document_issue_date.isoformat(), "documentExpiry": p.document_expiry.isoformat(),
    } for p in passengers]}


def supplier_expiry(value: Any, booked_at: datetime) -> datetime | None:
    """ExpiryTime (Pakistan time) when it is readable and 5 minutes to 24 hours after booking."""
    try:
        expiry = datetime.strptime(str(value).strip(), "%Y-%m-%d %H:%M:%S").replace(tzinfo=SUPPLIER_TIME_ZONE).astimezone(timezone.utc)
    except ValueError:
        return None
    return expiry if EXPIRY_MIN <= expiry - booked_at <= EXPIRY_MAX else None


class AlAyyanHoldProvider:
    """GroupHoldProvider for Al Ayyan. `transport` lets tests answer the HTTP calls."""

    supports_issue = False
    issue_unavailable_reason = "Issuing is not available for this provider yet"
    can_release = False
    supplier_hold_notice = None
    hold_time_source = "default"
    hold_minutes = 45  # only when the answer has no usable expiry (its holds last an hour)

    def __init__(self, transport: httpx.AsyncBaseTransport | None = None) -> None:
        self.transport = transport

    @property
    def sandbox(self) -> bool:
        """The test system: no real seat is held, so the booking takes no payment."""
        return inventory.is_test_system()

    def check_passengers(self, passengers: list[HoldPassenger]) -> list[tuple[int, str]]:
        missing = missing_traveler_details(passengers)
        return missing + [(index, "document_issue_date") for index, p in enumerate(passengers) if index not in {i for i, _ in missing} and (
            p.document_issue_date is None or p.document_issue_date >= min(date.today() + timedelta(days=1), p.document_expiry or date.max))]

    async def hold(self, ticket: GroupTicket, passengers: list[HoldPassenger], contact: HoldContact):
        from app.services.group_holds import HeldSeats, SupplierRefused  # late import: group_holds imports this module

        cost = supplier_cost(ticket)
        if cost is None:
            raise AlAyyanError("Al Ayyan fare has no price", error_code="no_price")
        body = booking_payload(ticket, passengers)
        timeout = httpx.Timeout(max(settings.vendor_timeout_seconds, 30.0), connect=3.0)
        async with httpx.AsyncClient(timeout=timeout, transport=self.transport) as client:
            token = await inventory._access_token(client, fresh=True)  # a new login, so the booking call needs no retry
            booked_at = datetime.now(timezone.utc)
            try:
                answer = await inventory._post(client, "BookGroup", body, "booking", token)  # never retried
            except AlAyyanError as error:
                if error.error_code in REFUSED:
                    raise SupplierRefused(error.error_code) from None
                raise
        answer = answer if isinstance(answer, dict) else {}
        reference, status = str(answer.get("SaleReferenceKey") or "").strip(), str(answer.get("Status") or "").strip().casefold()
        if not reference or status != "on_hold" or answer.get("BookingId") != ticket.supplier_group_id or answer.get("PassengersCount") != len(passengers):
            logger.warning("Al Ayyan booking not confirmed as a hold", extra={"status": status})
            raise AlAyyanError("Al Ayyan booking answer wasn't a confirmed hold", error_code="invalid_response")
        return HeldSeats(pnr=str(answer.get("PNRNo") or "").strip().upper() or None, supplier_ref=reference, cost_per_adult=cost,
                         supplier_answer={key: answer.get(key) for key in ANSWER_KEYS}, booked_at=booked_at,
                         supplier_expires_at=supplier_expiry(answer.get("ExpiryTime"), booked_at))

    async def price(self, held) -> GroupMoney:
        raise AlAyyanError("Al Ayyan has no price re-check for a hold", error_code="not_supported")

    async def release(self, held) -> None:
        raise AlAyyanError("Al Ayyan has no release or cancel call", error_code="not_supported")

    async def issue(self, held, cost_per_adult: GroupMoney) -> list[str]:
        raise AlAyyanError("Al Ayyan ticket issuing is not built", error_code="not_supported")
