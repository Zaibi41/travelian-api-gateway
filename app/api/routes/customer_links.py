"""Customer page links (PNR gap). Signed in: an agency for its own bookings, back office for any, makes, reads the state of
and turns off a booking's link. No sign-in: the customer's page reads that one booking by the link's token.

The public routes read only. An unknown, turned-off or expired token gets one and the same answer.
"""

import logging
import re
from datetime import datetime, timezone
from typing import Annotated

from fastapi import APIRouter, HTTPException, Path, Request
from fastapi.responses import JSONResponse, Response
from sqlalchemy.exc import SQLAlchemyError
from starlette.concurrency import run_in_threadpool

from app.api.routes.public import _ip
from app.core.agency_user import BookingViewer, agency_id_of
from app.db import bookings as booking_store, customer_links as store
from app.schemas.customer_links import CustomerLinkCreated, CustomerLinkState, PublicTrip, TripDocumentRequest, TripRequest
from app.services import admin_bookings, customer_trip as service, public_booking

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/customer-links", tags=["customer links"],
                   responses={401: {"description": "Not signed in."}, 403: {"description": "Role may not share bookings."},
                              404: {"description": "No such booking."}, 503: {"description": "Customer links are not available right now."}})
public_router = APIRouter(prefix="/public/trip", tags=["public website"],
                          responses={404: {"description": "This page is not available."}, 429: {"description": "Too many requests."}})
BookingId = Annotated[str, Path(max_length=64)]
#: Per IP. A document is drawn on each download, so it has the smaller allowance.
VIEW_LIMIT = public_booking.RateLimiter(60, 60)
DOCUMENT_LIMIT = public_booking.RateLimiter(10, 60)
NOT_AVAILABLE = "This page is not available."
_HEADERS = {"Cache-Control": "private, no-store", "X-Robots-Tag": "noindex", "Referrer-Policy": "no-referrer",
            "X-Content-Type-Options": "nosniff"}


def _now() -> datetime:
    return datetime.now(timezone.utc)


async def _db(call, *args):
    try:
        return await run_in_threadpool(call, *args)
    except (SQLAlchemyError, booking_store.BookingsUnavailable):
        logger.error("Customer links unavailable")
        raise HTTPException(503, "Customer links are not available right now.") from None


async def _mine(reference: str, viewer):
    """(the booking, its id) for a caller who may share it; anyone else's answers like a booking that doesn't exist."""
    booking = await _db(booking_store.read_booking, reference)
    agency = agency_id_of(viewer)
    if booking is None or not admin_bookings.visible_to(booking, viewer.visibility) or (
            agency is not None and not await _db(booking_store.agency_owns, reference, agency)):
        raise HTTPException(404, "Booking not found.")
    found = await _db(store.booking_ids, reference)
    if found is None:
        raise HTTPException(404, "Booking not found.")
    return booking, found[0]


@router.get("/{booking_id}", response_model=CustomerLinkState, response_model_exclude_none=True)
async def customer_link(viewer: BookingViewer, booking_id: BookingId):
    _, internal = await _mine(booking_id, viewer)
    link = await _db(store.current, internal, _now())
    return CustomerLinkState(active=link is not None, expires_at=link and link.expires_at, created_at=link and link.created_at)


@router.post("/{booking_id}", response_model=CustomerLinkCreated, status_code=201,
             responses={409: {"description": "Nothing to share: no travel dates, or the trip ended over 30 days ago."}})
async def create_customer_link(viewer: BookingViewer, booking_id: BookingId, response: Response):
    """A new link to the booking's customer page. A link made before for this booking stops working."""
    booking, internal = await _mine(booking_id, viewer)
    try:
        url, expires = await _db(service.create, booking, internal, viewer.user_id, _now())
    except service.NotShareable as error:
        raise HTTPException(409, str(error)) from None
    response.headers["Cache-Control"] = "no-store"
    return CustomerLinkCreated(url=url, expires_at=expires)


@router.delete("/{booking_id}", response_model=CustomerLinkState, response_model_exclude_none=True)
async def turn_off_customer_link(viewer: BookingViewer, booking_id: BookingId):
    _, internal = await _mine(booking_id, viewer)
    await _db(store.revoke, internal, _now())
    return CustomerLinkState(active=False)


async def _shared(token: str, request: Request, limiter):
    if not limiter.allow(_ip(request)):
        raise HTTPException(429, "Too many requests. Try again in a minute.", headers={"Retry-After": "60", **_HEADERS})
    booking = await _db(service.booking_for_token, token, _now())
    if booking is None:
        raise HTTPException(404, NOT_AVAILABLE, headers=_HEADERS)
    return booking


# POST so the token travels in the body: never in an address that servers or proxies log. It reads only.
@public_router.post("", response_model=PublicTrip, response_model_exclude_none=True)
async def public_trip(body: TripRequest, request: Request):
    booking = await _shared(body.token, request, VIEW_LIMIT)
    trip = await _db(service.view, booking, _now())
    return JSONResponse(trip.model_dump(mode="json", exclude_none=True), headers=_HEADERS)


@public_router.post("/document", response_class=Response,
                    responses={200: {"content": {"application/pdf": {}, "image/png": {}}}})
async def public_trip_document(body: TripDocumentRequest, request: Request):
    booking = await _shared(body.token, request, DOCUMENT_LIMIT)
    found = await _db(service.printable, booking, body.format, _now())
    if found is None:
        raise HTTPException(404, NOT_AVAILABLE, headers=_HEADERS)
    content, media, name = found
    safe = re.sub(r"[^A-Za-z0-9._-]", "_", booking.booking_id)
    return Response(content, media_type=media, headers={**_HEADERS, "Content-Disposition": f'attachment; filename="{safe}-{name}"'})
