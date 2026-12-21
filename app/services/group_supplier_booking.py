"""FSD Ameer-e-Millat: the booking made at the supplier by staff, after payment is confirmed.

The supplier has no hold and no cancel, so nothing is ever sent when a customer or agent picks a seat. The booking stays a
request; once its money is recorded in full, staff send the supplier's create-booking (POST /api/create/booking) here, once.
Behind FSD_AMEER_E_MILLAT_BOOKING_ENABLED (default off). The supplier's answer is stored as it came; its `status` is not known
to mean anything, so the booking is "sent", never "confirmed". A send is never repeated automatically: a timeout may have booked.
"""

from __future__ import annotations

import logging
from datetime import datetime, timezone

import httpx
from starlette.concurrency import run_in_threadpool

from app.core.config import settings
from app.core.field_visibility import ISSUE_TICKETS, BackOfficeUser
from app.db import booking_people, group_holds as store
from app.schemas.group_holds import GroupSupplierBookingResult
from app.services.group_holds import GroupHoldError, read
from app.vendors.group_ticketing.fsd_ameer_e_millat import booking as client
from app.vendors.group_ticketing.fsd_ameer_e_millat.inventory import NAME, FsdError, is_configured

logger = logging.getLogger(__name__)
#: HTTP answers that mean the supplier refused the request (nothing booked, so staff may try again after fixing it).
REFUSED = {"upstream_http_400", "upstream_http_404", "upstream_http_409", "upstream_http_422"}
#: Booking states a create-booking may be sent for (a request normally; the others never occur for this supplier today).
SENDABLE = {"requested", "held", "confirmed", "paid_not_ticketed"}
EXPLAIN = {"not_enough_seats": "The supplier shows fewer seats than this booking needs.",
           "invalid_passenger": "A traveler's title, passport number, date of birth or passport expiry can't be sent to the supplier."}


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _guard(viewer: BackOfficeUser) -> None:
    if not viewer.can(ISSUE_TICKETS) or not viewer.visibility.supplier_names:
        raise GroupHoldError(403, "Sending a booking to the supplier needs the issue tickets permission and access to supplier names.", "not_allowed")
    if not (settings.fsd_ameer_e_millat_booking_enabled and is_configured()):
        raise GroupHoldError(409, "Booking at this supplier is not switched on.", "not_enabled")


async def send(reference: str, viewer: BackOfficeUser, transport: httpx.AsyncBaseTransport | None = None) -> GroupSupplierBookingResult:
    _guard(viewer)
    try:
        booking = await run_in_threadpool(store.load, reference)
    except store.GroupHoldRefused as error:
        raise GroupHoldError(error.status, error.message, error.code) from None
    if booking.provider != NAME:
        raise GroupHoldError(409, "This booking is not with that supplier.", "not_supported")
    if booking.booking_status not in SENDABLE:
        raise GroupHoldError(409, "This booking is not open any more. Nothing was sent.", "not_open")
    if booking.total_minor <= 0 or booking.paid_minor < booking.total_minor:
        raise GroupHoldError(409, "Record the full payment first. Nothing was sent.", "payment_due")
    if booking.supplier_booking.get("state") in store.SENT_STATES:
        raise GroupHoldError(409, "This booking was already sent to the supplier. Check the supplier before sending it again.", "already_sent")
    group_id = (booking.source or {}).get("supplier_group_id")
    people = await run_in_threadpool(booking_people.read, reference)
    if not group_id or people is None or people.customer is None or not people.travelers:
        raise GroupHoldError(409, "This booking has no supplier group or travelers to send. Nothing was sent.", "not_sendable")
    name, email = await run_in_threadpool(store.agent_details, viewer.user_id)
    if not email:
        raise GroupHoldError(409, "Your account has no verified email to send as the agent. Nothing was sent.", "no_agent_email")
    travelers = [{"type": t.passenger_type, "title": t.title, "first_name": t.first_name, "last_name": t.last_name,
                  "document_number": t.document_number, "date_of_birth": t.date_of_birth, "document_expiry": t.document_expiry}
                 for t in people.travelers]
    try:
        body = client.booking_body(str(group_id), name or email, email, f"{people.customer.phone_code}{people.customer.phone}", travelers)
    except FsdError as error:
        raise GroupHoldError(422, EXPLAIN.get(error.error_code, "The booking can't be sent to the supplier."), "invalid_passengers") from None

    sent = False

    async def before_send() -> None:
        nonlocal sent
        try:
            await run_in_threadpool(store.claim_supplier_booking, reference, viewer.user_id, _now())
        except store.GroupHoldRefused as error:
            raise GroupHoldError(error.status, error.message, error.code) from None
        sent = True

    try:
        answer = await client.create_booking(body, before_send, transport)
    except GroupHoldError:
        raise
    except Exception as error:  # noqa: BLE001 - recorded below; never retried
        code = getattr(error, "error_code", type(error).__name__)
        if not sent or code in REFUSED:  # nothing reached the supplier, or it refused the request: staff may try again
            if sent:
                await run_in_threadpool(store.save_supplier_booking_state, reference, viewer.user_id, {"state": "not_sent", "reason": code, "at": _now().isoformat()},
                                        "supplier_booking_refused")
            logger.warning("FSD Ameer-e-Millat booking not sent", extra={"reference": reference, "reason": code})
            if code in EXPLAIN:
                raise GroupHoldError(409, EXPLAIN[code] + " Nothing was sent.", code) from None
            return GroupSupplierBookingResult(result="not_sent", message="The supplier didn't take the booking. Nothing was booked; you can try again.",
                                              hold=await read(reference, viewer))
        await run_in_threadpool(store.save_supplier_booking_state, reference, viewer.user_id, {"state": "unknown", "reason": code, "at": _now().isoformat()},
                                "supplier_booking_unconfirmed")
        logger.error("FSD Ameer-e-Millat booking outcome unknown: check the supplier", extra={"reference": reference, "reason": code})
        return GroupSupplierBookingResult(result="unknown", message="The supplier's answer wasn't received. Don't send again: check the supplier.",
                                          hold=await read(reference, viewer))
    state = {"state": "sent", "at": _now().isoformat(), "answer": answer, "meaning": "unknown"}  # the answer as it came
    try:
        await run_in_threadpool(store.save_supplier_booking_state, reference, viewer.user_id, state, "supplier_booking_sent")
    except Exception as error:  # noqa: BLE001 - the claim ('submitting') stays, so it can't be sent twice
        logger.critical("FSD Ameer-e-Millat booking answer not recorded: check the supplier",
                        extra={"reference": reference, "error_type": type(error).__name__})
    return GroupSupplierBookingResult(result="sent", message="Sent to the supplier. What its booking status means isn't confirmed: check it with the supplier.",
                                      hold=await read(reference, viewer))
