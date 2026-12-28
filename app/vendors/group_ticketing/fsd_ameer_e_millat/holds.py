"""FSD Ameer-e-Millat seat holds: the supplier's create-booking is the hold (owner, December 2026).

It creates a real booking. The supplier has no release or cancel call, so nothing is sent when our hold ends: staff release
it with the supplier by hand. Its documented answers carry no hold time; when a live one does (booking.EXPIRY_KEYS), in the
create answer or in show/booking, it is the hold's expiry, else Travelian's own time limit applies. Never retried: a timeout or
server error may have booked. Behind FSD_AMEER_E_MILLAT_BOOKING_ENABLED (default off). Staff and agency holds only.
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from datetime import datetime, timezone

import httpx

from app.core.config import settings
from app.schemas.group_ticketing import GroupTicket
from app.schemas.live_flights import HoldContact, HoldPassenger
from app.services.group_ticketing_view import GroupMoney, supplier_cost
from app.vendors.group_ticketing.al_haider.holds import missing_traveler_details
from app.vendors.group_ticketing.fsd_ameer_e_millat import booking
from app.vendors.group_ticketing.fsd_ameer_e_millat.inventory import FsdError, is_configured


def enabled() -> bool:
    return bool(settings.fsd_ameer_e_millat_booking_enabled and is_configured())


class FsdHoldProvider:
    """GroupHoldProvider for FSD Ameer-e-Millat. `transport` lets tests answer the HTTP calls."""

    supports_issue = False
    issue_unavailable_reason = "Issuing is not available for this provider yet"
    can_release = False
    supplier_hold_notice = None
    #: The hold books at the supplier: app.services.group_holds claims the booking right before the call.
    books_on_hold = True

    def __init__(self, transport: httpx.AsyncBaseTransport | None = None) -> None:
        self.transport = transport

    def check_passengers(self, passengers: list[HoldPassenger]) -> list[tuple[int, str]]:
        return missing_traveler_details(passengers)

    async def hold(self, ticket: GroupTicket, passengers: list[HoldPassenger], contact: HoldContact, *,
                   agent: tuple[str, str] | None = None, before_send: Callable[[], Awaitable[None]] | None = None):
        """agent: (name, verified email) of the signed-in user. SupplierRefused: nothing was booked. Any other error after
        before_send ran: unknown."""
        from app.services.group_holds import HeldSeats, SupplierRefused  # late import: group_holds imports this module

        cost = supplier_cost(ticket)
        sent = False

        async def claim() -> None:
            nonlocal sent
            if before_send:
                await before_send()
            sent = True

        try:
            if cost is None or agent is None or not ticket.supplier_group_id:
                raise FsdError("the booking has no price, agent or group", error_code="not_sendable")
            travelers = [{"type": p.type, "title": p.title, "first_name": p.first_name, "last_name": p.last_name,
                          "document_number": p.document_number, "date_of_birth": p.date_of_birth, "document_expiry": p.document_expiry}
                         for p in passengers]
            body = booking.booking_body(ticket.supplier_group_id, agent[0], agent[1], f"{contact.phone_code}{contact.phone}", travelers)
            answer = await booking.create_booking(body, claim, self.transport)
        except FsdError as error:
            if not sent or error.error_code in booking.REFUSED:
                raise SupplierRefused(error.error_code) from None
            raise
        if not isinstance(answer, dict) or answer.get("success") is not True:
            raise FsdError("the booking answer didn't say it succeeded", error_code="invalid_response")
        booked_at = datetime.now(timezone.utc)
        number = booking.booking_id(answer)
        expires, shown = booking.expiry_from(answer, booked_at), None
        if expires is None and number:
            shown = await booking.show_booking(number, self.transport)
            expires = booking.expiry_from(shown, booked_at)
        return HeldSeats(pnr=None, supplier_ref=number or f"group-{ticket.supplier_group_id}", cost_per_adult=cost,
                         supplier_answer={"create": answer, "show": shown}, booked_at=booked_at, supplier_expires_at=expires)

    async def price(self, held) -> GroupMoney:
        raise FsdError("FSD Ameer-e-Millat has no price re-check for a booking", error_code="not_supported")

    async def release(self, held) -> None:
        raise FsdError("FSD Ameer-e-Millat has no release or cancel call", error_code="not_supported")

    async def issue(self, held, cost_per_adult: GroupMoney) -> list[str]:
        raise FsdError("FSD Ameer-e-Millat ticket issuing is not built", error_code="not_supported")
