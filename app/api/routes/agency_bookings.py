"""My Bookings for an agency owner or agency staff: the same list and detail as the admin Bookings screen, for the caller's
own agency only (bookings made by users of that agency, or stamped with its agency_id).

Read-only. Field visibility is NONE: no supplier names, supplier cost, margin or profit, and no actions (record payment,
issue tickets, supplier cancel). Search by booking ID or PNR uses `q`.
"""

import logging
from typing import Annotated

from fastapi import APIRouter, HTTPException, Path, Query
from fastapi.concurrency import run_in_threadpool
from sqlalchemy.exc import SQLAlchemyError

from app.api.routes.admin_dashboard import _now
from app.api.routes.agency_dashboard import Viewer, _read_bookings
from app.core.config import settings
from app.core.field_visibility import NONE
from app.db import booking_people
from app.schemas.admin_bookings import BookingDetail, BookingList, BookingStatus, Card, DateType, IssuanceStatus, PaymentStatus, Product
from app.schemas.admin_dashboard import Period
from app.services import admin_bookings as service

logger = logging.getLogger(__name__)

router = APIRouter(
    prefix="/agency/bookings",
    tags=["agency bookings"],
    responses={403: {"description": "Caller is not an agency user with an active agency."}, 503: {"description": "Booking data is not available."}},
)


def _clean(value: str | None) -> str | None:
    return value.strip().lower() if value and value.strip() else None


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
    bookings = await run_in_threadpool(_read_bookings, viewer)
    return service.build_list(bookings, query, _now(), settings.dashboard_expiring_hold_hours, NONE)


@router.get("/{booking_id}", response_model=BookingDetail, response_model_exclude_none=True, responses={404: {"description": "No such booking in this agency."}})
async def agency_booking_detail(viewer: Viewer, booking_id: Annotated[str, Path(max_length=64)]):
    bookings = await run_in_threadpool(_read_bookings, viewer)
    booking = service.find_booking(bookings, booking_id)
    if booking is None or not service.visible_to(booking, NONE):
        raise HTTPException(404, "Booking not found.")
    try:
        people = await run_in_threadpool(booking_people.read, booking.booking_id)
    except (SQLAlchemyError, HTTPException):
        logger.warning("Booking people read failed")
        people = None
    detail = service.build_detail(booking, NONE, people, today=_now().date(), can_record_payments=False, can_issue_tickets=False)
    detail.can_correct = False
    # Internal to Travelian: staff audit trail (actor ids, supplier answers), email delivery problems, and the payment rows
    # (receiving account, who recorded them). The agency keeps the amounts paid and due.
    detail.audit = None
    detail.customer_email_problems = None
    detail.payments = None
    return detail
