"""FSD Ameer-e-Millat create-booking: sent as the seat hold (holds.py; owner: "create booking is the hold"), or by staff after
payment for a booking that was not sent at hold (app.services.group_supplier_booking).

POST /api/create/booking, JSON: {group_id, agency_info: {group_id, agent_name, agency_name, email, mobile, adults, child, infant,
agent_notes}, booking_details: [{surname, given_name, title ("MR", "MRS", "MS", "CHD", "INF"), passport_no, dob, doe}]}.
Read in the owner's collection: the example answer is {"error": false, "success": true, "message": "Booking details successfully
submitted.", "data": {"id", "group_id", "adults", "child", "infant", "fares", "status": 0, ...}}. What `status` means is NOT known,
and the supplier has no hold, no cancel and no stated hold time, so the answer is kept as it came and read as "unknown".
An answer with success false or error true means nothing was booked, also on HTTP 200.
It is sent once and never retried: a timeout may have booked (gateway AGENTS.md, booking creation).
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from datetime import date, datetime, timedelta, timezone
from typing import Any

import httpx

from app.core.config import settings
from app.vendors.group_ticketing.fsd_ameer_e_millat import inventory
from app.vendors.group_ticketing.fsd_ameer_e_millat.inventory import FsdError

#: HTTP answers (and a success:false answer) that mean the supplier refused: nothing booked.
REFUSED = {"upstream_http_400", "upstream_http_404", "upstream_http_409", "upstream_http_422", "supplier_refused"}
#: The supplier's examples carry no hold time; the owner says the live system gives one. Only these names are read.
EXPIRY_KEYS = ("expires_at", "expired_at", "expire_at", "expiry_at", "expiry", "expiry_time", "expiry_date", "expire_time", "expired_time",
               "hold_expires_at", "hold_expiry", "time_limit", "valid_till", "valid_until")
#: A time further ahead than this is not believed.
EXPIRY_MAX = timedelta(days=30)

#: Our traveler title -> the supplier's. A child and an infant are titled by their type ("CHD", "INF").
TITLES = {"MR": "MR", "MRS": "MRS", "MISS": "MS"}


def _title(passenger_type: str, title: str | None) -> str:
    if passenger_type in ("CHD", "INF"):
        return passenger_type
    if (title or "").upper() not in TITLES:
        raise FsdError("a traveler's title can't be sent to the supplier", error_code="invalid_passenger")
    return TITLES[(title or "").upper()]


def refused(answer: Any) -> bool:
    """success false or error true: the supplier did nothing."""
    return isinstance(answer, dict) and (answer.get("success") is False or answer.get("error") is True)


def booking_data(answer: Any) -> dict[str, Any]:
    """The booking inside an answer: under `data` (create-booking) or at the top (show/booking)."""
    if not isinstance(answer, dict):
        return {}
    return answer["data"] if isinstance(answer.get("data"), dict) else answer


def booking_id(answer: Any) -> str | None:
    value = str(booking_data(answer).get("id") or "").strip()
    return value or None


def expiry_from(answer: Any, booked_at: datetime) -> datetime | None:
    """The supplier's hold time, or None. A value without a time zone is read as Pakistan time; a date without a clock time,
    a time not after the booking, or one more than EXPIRY_MAX ahead is ignored."""
    data = booking_data(answer)
    places = [data, data.get("booking") if isinstance(data.get("booking"), dict) else {}, answer if isinstance(answer, dict) else {}]
    for place in places:
        for key in EXPIRY_KEYS:
            value = place.get(key)
            if not isinstance(value, str) or len(value.strip()) < 16:
                continue
            try:
                moment = datetime.fromisoformat(value.strip())
            except ValueError:
                continue
            if moment.tzinfo is None:
                moment = moment.replace(tzinfo=inventory.SUPPLIER_TIME_ZONE)
            if booked_at < moment <= booked_at + EXPIRY_MAX:
                return moment.astimezone(timezone.utc)
    return None


async def show_booking(number: str, transport: httpx.AsyncBaseTransport | None = None) -> Any:
    """GET /api/show/booking/{id} (read-only). None when it can't be read or says it failed."""
    try:
        async with httpx.AsyncClient(timeout=inventory._timeout(), transport=transport) as client:
            answer = await inventory.get(client, f"show/booking/{number}", "booking detail")
    except FsdError:
        return None
    return None if refused(answer) else answer


def booking_body(group_id: str, agent_name: str, email: str, mobile: str, travelers: list[dict[str, Any]],
                 agent_notes: str | None = None) -> dict[str, Any]:
    """travelers: type (ADT/CHD/INF), title, first_name, last_name, document_number, date_of_birth, document_expiry."""
    if not travelers or any(not t.get("document_number") or not t.get("date_of_birth") or not t.get("document_expiry") for t in travelers):
        raise FsdError("every traveler needs a passport number, date of birth and expiry", error_code="invalid_passenger")
    count = {kind: sum(1 for t in travelers if t["type"] == kind) for kind in ("ADT", "CHD", "INF")}
    return {
        "group_id": int(group_id) if str(group_id).isdigit() else group_id,
        "agency_info": {"group_id": int(group_id) if str(group_id).isdigit() else group_id, "agent_name": agent_name,
                        "agency_name": settings.fsd_ameer_e_millat_agency_name, "email": email, "mobile": mobile,
                        "adults": count["ADT"], "child": count["CHD"] or None, "infant": count["INF"] or None, "agent_notes": agent_notes},
        "booking_details": [{
            "surname": t["last_name"], "given_name": t["first_name"], "title": _title(t["type"], t.get("title")),
            "passport_no": t["document_number"], "dob": _iso(t["date_of_birth"]), "doe": _iso(t["document_expiry"]),
        } for t in travelers],
    }


def _iso(value: Any) -> str:
    return value.isoformat() if isinstance(value, date) else str(value)


async def create_booking(body: dict[str, Any], before_send: Callable[[], Awaitable[None]] | None = None,
                         transport: httpx.AsyncBaseTransport | None = None) -> Any:
    """One create-booking call, after a check of the group's seats. before_send runs right before it (the caller marks the
    booking as sent there). Returns the supplier's answer unchanged (FsdError "supplier_refused" when it says it failed). Never retried."""
    needed = int(body["agency_info"]["adults"] or 0) + int(body["agency_info"]["child"] or 0)  # infants take no seat
    async with httpx.AsyncClient(timeout=httpx.Timeout(max(settings.vendor_timeout_seconds, 30.0), connect=3.0), transport=transport) as client:
        token = await inventory.login(client)  # a new login, so the booking call itself needs no retry
        seats = await inventory.get(client, f"available/seats/{body['group_id']}", "seats")
        left = inventory._seats(seats.get("seats")) if isinstance(seats, dict) else None
        if left is not None and left < needed:
            raise FsdError("the supplier shows fewer seats than the booking needs", error_code="not_enough_seats")
        if before_send:
            await before_send()
        answer = await inventory._send(client, "POST", "create/booking", "booking", token=token, json=body)  # never retried
        if refused(answer):
            raise FsdError("the supplier refused the booking", error_code="supplier_refused")
        return answer
