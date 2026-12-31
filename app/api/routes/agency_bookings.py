"""My Bookings for an agency owner or agency staff: the same list and detail as the admin Bookings screen, for the caller's
own agency only (bookings made by users of that agency, or stamped with its agency_id).

Read-only. Field visibility is NONE: no supplier names, supplier cost, margin or profit, and no actions (record payment,
issue tickets, supplier cancel). Search by booking ID or PNR uses `q`.
"""

import logging
import re
from typing import Annotated, Literal

from fastapi import APIRouter, HTTPException, Path, Query
from fastapi.responses import Response
from pydantic import create_model
from fastapi.concurrency import run_in_threadpool
from sqlalchemy.exc import SQLAlchemyError

from app.api.routes.admin_dashboard import _now
from app.api.routes.agency_dashboard import Viewer, _read_bookings
from app.core.config import settings
from app.core.field_visibility import NONE
from app.db import booking_people
from app.schemas.admin_bookings import BookingDetail, BookingList, BookingStatus, Card, DateType, IssuanceStatus, PaymentStatus, Product
from app.schemas.admin_dashboard import Period
from app.documents import common as document_common, invoice as invoice_document, respond
from app.services import admin_bookings as service
from app.services import itinerary_pdf as itinerary_pdf_service
from app.documents import flight_booking

logger = logging.getLogger(__name__)

#: What an agency may see of a booking: an allowlist, so a field added to the admin detail later stays staff-only until it is
#: listed here. Left out on purpose: supplier and provider data, cost, audit trail, payment rows and receiving accounts, payment
#: slips and shortfall notes, reseller channel, email problems, hotel supplier state, and every can_* action flag.
AGENCY_DETAIL_FIELDS = (
    "test", "fare_terms", "source", "sample", "sample_label", "booking_id", "pnr", "product", "customer_or_agency", "statuses", "amount",
    "deadline", "created_at", "updated_at", "fare", "customer", "passengers", "itinerary", "amount_paid", "amount_due",
    "sections_not_available", "final_pnr", "group_ticketing_status", "itinerary_available",
    "manual_release_notice",
)
#: gateway#102: the price as recorded at booking time is on the back office's Fare tab only (the discount added to the price
#: can give the cost behind it).
STAFF_ONLY_FARE_FIELDS = ("booked_price", "searched_price", "price_difference", "base_fare", "taxes_and_fees", "discount",
                          "taxes", "fees", "service_charge")
AgencyBookingDetail = create_model(
    "AgencyBookingDetail", **{name: (BookingDetail.model_fields[name].annotation, BookingDetail.model_fields[name]) for name in AGENCY_DETAIL_FIELDS},
)

router = APIRouter(
    prefix="/agency/bookings",
    tags=["agency bookings"],
    responses={403: {"description": "Caller is not an agency user with an active agency."}, 503: {"description": "Booking data is not available."}},
)


def _clean(value: str | None) -> str | None:
    return value.strip().lower() if value and value.strip() else None


def _name_customers(items, bookings) -> None:
    """The "Customer or agency" column names the customer here: the agency is the caller itself (travelian#470).
    A booking with no saved customer keeps the agency's name."""
    names = {booking.booking_id: booking.customer_name for booking in bookings}
    for item in items:
        item.customer_or_agency = names.get(item.booking_id) or item.customer_or_agency


@router.get("", response_model=BookingList, response_model_exclude_none=True)
async def list_agency_bookings(
    viewer: Viewer,
    product: Product | None = None,
    period: Period = "all",
    date_type: DateType = "created",
    q: Annotated[str | None, Query(max_length=64, description="Booking ID or PNR.")] = None,
    booking_status: BookingStatus | None = None,
    payment_status: PaymentStatus | None = None,
    issuance_status: IssuanceStatus | None = None,
    card: Annotated[Card | None, Query(description="List only the rows this card counts.")] = None,
    limit: Annotated[int, Query(ge=1, le=200)] = 50,
    offset: Annotated[int, Query(ge=0)] = 0,
):
    query = service.BookingListQuery(
        product=product, period=period, date_type=date_type, q=_clean(q), booking_status=booking_status,
        payment_status=payment_status, issuance_status=issuance_status, provider=None, agency=None, card=card, limit=limit, offset=offset,
    )
    bookings = await run_in_threadpool(_read_bookings, viewer, True)
    result = service.build_list(bookings, query, _now(), settings.dashboard_expiring_hold_hours, NONE)
    _name_customers(result.items, bookings)
    return result


@router.get("/{booking_id}", response_model=AgencyBookingDetail, response_model_exclude_none=True, responses={404: {"description": "No such booking in this agency."}})
async def agency_booking_detail(viewer: Viewer, booking_id: Annotated[str, Path(max_length=64)]):
    bookings = await run_in_threadpool(_read_bookings, viewer, True)
    booking = service.find_booking(bookings, booking_id)
    if booking is None or not service.visible_to(booking, NONE):
        raise HTTPException(404, "Booking not found.")
    try:
        people = await run_in_threadpool(booking_people.read, booking.booking_id)
    except (SQLAlchemyError, HTTPException):
        logger.warning("Booking people read failed")
        people = None
    detail = service.build_detail(booking, NONE, people, today=_now().date(), can_record_payments=False, can_issue_tickets=False)
    _name_customers([detail], [booking])
    if booking.product == "group":
        from app.services import group_holds

        detail.manual_release_notice = await group_holds.manual_release_notice_for(booking.booking_id, viewer)
    detail.fare = detail.fare.model_copy(update=dict.fromkeys(STAFF_ONLY_FARE_FIELDS))
    return AgencyBookingDetail(**{name: getattr(detail, name) for name in AGENCY_DETAIL_FIELDS})


@router.get(
    "/{booking_id}/itinerary.pdf", response_class=Response,
    responses={200: {"content": {"application/pdf": {}, "image/png": {}}}, 404: {"description": "No such booking in this agency."},
               409: {"description": "A group booking that isn't Ticketed yet."}},
)
async def agency_itinerary(viewer: Viewer, booking_id: Annotated[str, Path(max_length=64)],
                           format: Literal["pdf", "png"] = "pdf", fare: bool = True):
    """The booking's itinerary / e-ticket with the agency's own logo, name and filled-in contact details, never Travelian's
    (travelian#422). Same content rules as the admin one: never a supplier name, cost or profit."""
    from app.services.group_ticketing_status import ITINERARY_NOT_YET, ticketing_status

    bookings = await run_in_threadpool(_read_bookings, viewer, True)
    booking = service.find_booking(bookings, booking_id)
    if booking is None or not service.visible_to(booking, NONE):
        raise HTTPException(404, "Booking not found.")
    try:
        people = await run_in_threadpool(booking_people.read, booking_id)
    except SQLAlchemyError:
        raise HTTPException(503, "Booking details are not available.") from None
    paid = sum(payment.amount_minor for payment in people.payments) if people else 0
    pnr = service.visible_pnr(booking, NONE)
    if booking.product == "group":
        if ticketing_status(booking.status, booking.ticket_status, booking.final_pnr, paid >= (booking.total_minor or 0)) != "ticketed":
            raise HTTPException(409, ITINERARY_NOT_YET)
        pnr = booking.final_pnr
    document = itinerary_pdf_service.document_for(booking, people, pnr=pnr, show_fare=fare)
    document.booking_print = True
    if fare and booking.product == "flight":
        document.customer_fare = await run_in_threadpool(flight_booking.quoted_fare, booking.booking_id, viewer.agency_id)
    await run_in_threadpool(itinerary_pdf_service.brand_for_agency, document, viewer.agency_id)
    content = await run_in_threadpool(itinerary_pdf_service.render_png if format == "png" else itinerary_pdf_service.render, document, _now())
    safe = re.sub(r"[^A-Za-z0-9._-]", "_", booking.booking_id)
    media, filename = "application/pdf", f"{safe}{'' if fare else '-no-fare'}.pdf"
    if format == "png":
        media, filename = "image/png", f"{safe}-itinerary{'' if fare else '-no-fare'}.png"
    return Response(content, media_type=media, headers={"Content-Disposition": f'attachment; filename="{filename}"', "Cache-Control": "no-store"})


@router.get("/{booking_id}/invoice.pdf", response_class=Response,
            responses={200: {"content": {"application/pdf": {}}}, 404: {"description": "No such booking in this agency."},
                       409: {"description": "Nothing to invoice yet (no price, or cancelled or expired)."}})
async def agency_invoice(viewer: Viewer, booking_id: Annotated[str, Path(max_length=64)]):
    """The agency's sale invoice for a booking: the agency's name and logo, the customer, the travelers with the fare, Total, Paid
    and Due. Never a supplier name, cost or profit. No tax lines (they wait for the accountant, spec item 9)."""
    bookings = await run_in_threadpool(_read_bookings, viewer, True)
    booking = service.find_booking(bookings, booking_id)
    if booking is None or not service.visible_to(booking, NONE):
        raise HTTPException(404, "Booking not found.")
    if not booking.total_minor or booking.status in ("cancelled", "expired"):
        raise HTTPException(409, "There is no invoice for a booking without a price, or one that was cancelled or expired.")
    try:
        people = await run_in_threadpool(booking_people.read, booking_id)
    except SQLAlchemyError:
        raise HTTPException(503, "Booking details are not available.") from None
    document = itinerary_pdf_service.document_for(booking, people, pnr=service.visible_pnr(booking, NONE), show_fare=True)

    def invoice():
        return invoice_document.from_booking(document, document_common.brand(viewer.agency_id), _now())

    safe = re.sub(r"[^A-Za-z0-9._-]", "_", booking.booking_id)
    return await run_in_threadpool(lambda: respond.pdf(invoice(), f"{safe}-invoice.pdf", "attachment"))
