"""Ticket quotations (gateway#101): made from a flight search result, shared by WhatsApp text and PDF, revised, and accepted
after the fare is revalidated. Back office sees every quotation; agency owner and staff only their own agency's.

The public routes (no sign-in) serve one quotation by its unguessable share token: what the customer needs, never
supplier names, cost, margin, ids, or who made it beyond the agency's name.
"""

import logging
from typing import Annotated

from fastapi import APIRouter, HTTPException, Path, Query, Request
from fastapi.responses import JSONResponse, Response
from sqlalchemy.exc import SQLAlchemyError
from starlette.concurrency import run_in_threadpool

from app.api.routes.public import _ip
from app.core.agency_user import BookingViewer
from app.db import quotations as store
from app.schemas.quotations import (QuotationReceived, QuoteTerms, ManualQuotationCreate, ManualQuotationPreviewView, PublicQuotationView, QuotationAccept, QuotationAccepted, QuotationBooking, QuotationCreate, QuotationList,
                                    QuotationPreview, QuotationPreviewView,
                                    QuotationRevise, QuotationShare, QuotationSummary, QuotationView, StatusFilter)
from app.documents import quotation as quotation_document, render as documents, respond
from app.services import public_booking, quotations as service

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/quotations", tags=["quotations"],
                   responses={401: {"description": "Not signed in."}, 403: {"description": "Role may not use quotations."},
                              503: {"description": "Quotations are not available right now."}})
public_router = APIRouter(prefix="/public/quotations", tags=["public quotations"],
                          responses={404: {"description": "No such quotation."}, 429: {"description": "Too many requests."}})
QuotationId = Annotated[str, Path(pattern=r"^[0-9a-f-]{36}$")]
Token = Annotated[str, Path(pattern=r"^[A-Za-z0-9_-]{20,64}$")]
#: Reads of a shared link per IP per minute.
PUBLIC_LIMIT = public_booking.RateLimiter(60, 60)


def _refused(error: service.QuotationError) -> JSONResponse:
    return JSONResponse({"detail": error.message, "code": error.code, **error.extra}, status_code=error.status)


async def _db(call, *args, **kwargs):
    try:
        return await run_in_threadpool(call, *args, **kwargs)
    except SQLAlchemyError:
        logger.error("Quotations unavailable")
        raise HTTPException(503, "Quotations are not available right now.") from None


async def _mine(quotation_id: str, viewer) -> store.Quotation:
    quotation = await _db(store.get, quotation_id)
    if quotation is None or not service.in_scope(quotation, viewer):  # another agency's: the same answer as none
        raise HTTPException(404, "No such quotation.")
    return quotation


async def _changeable(quotation_id: str, viewer) -> store.Quotation:
    quotation = await _mine(quotation_id, viewer)
    if not service.can_change(quotation, viewer):
        raise HTTPException(403, "Only the agency or team that made this quotation can change it.")
    return quotation


@router.post("", response_model=QuotationView, status_code=201,
             responses={404: {"description": "Search expired."}, 409: {"description": "Fare gone or no selling price."},
                        422: {"description": "Selection can't be priced, or a bad valid-until time."}, 502: {"description": "Supplier failed; nothing saved."}})
async def create_quotation(body: QuotationCreate, viewer: BookingViewer):
    """Quote the selected fares of a flight search: repriced now with the supplier, priced for the caller's own channel, plus the
    caller's markup. Do it while the search is still valid (its expires_at)."""
    try:
        return service.view(await service.create(viewer, body), viewer)
    except service.QuotationError as error:
        return _refused(error)


@router.post("/preview", response_model=QuotationPreviewView, response_model_exclude_none=True,
             responses={404: {"description": "Search expired."}, 409: {"description": "Fare gone or no selling price."},
                        422: {"description": "Selection can't be priced, or a bad valid-until time."}, 502: {"description": "Supplier failed."}})
async def preview_quotation(body: QuotationPreview, viewer: BookingViewer):
    """The document and price the customer would get for these search fares and this markup. Nothing is saved."""
    try:
        quotation, percent = await service.preview(viewer, body)
    except service.QuotationError as error:
        return _refused(error)
    page = await run_in_threadpool(_page, quotation)
    money = lambda minor: {"amount_minor": minor, "currency": quotation.currency}  # noqa: E731
    return QuotationPreviewView(html=page, fare=money(quotation.fare_minor), markup=money(quotation.markup_minor),
                                markup_percent=percent, total=money(quotation.total_minor), valid_until=quotation.valid_until)


@router.post("/manual/preview", response_model=ManualQuotationPreviewView, response_model_exclude_none=True,
             responses={422: {"description": "A field is missing or wrong, or a bad valid-until time."}})
async def preview_manual_quotation(body: ManualQuotationCreate, viewer: BookingViewer):
    """The document and prices of a quotation typed by hand. Nothing is saved."""
    try:
        quotation, percent = await service.manual_preview(viewer, body)
    except service.QuotationError as error:
        return _refused(error)
    page = await run_in_threadpool(_page, quotation)
    money = lambda minor: {"amount_minor": minor, "currency": quotation.currency}  # noqa: E731
    return ManualQuotationPreviewView(html=page, price_lines=service.price_lines_view(quotation),
                                      fare=money(quotation.fare_minor), markup=money(quotation.markup_minor), markup_percent=percent,
                                      subtotal=money(quotation.subtotal_minor), discount=money(quotation.discount_minor), tax=money(quotation.tax_minor),
                                      total=money(quotation.total_minor), valid_until=quotation.valid_until)


@router.post("/manual", response_model=QuotationView, response_model_exclude_none=True, status_code=201,
             responses={409: {"description": "The total differs from the previewed one (price_changed)."},
                        422: {"description": "A field is missing or wrong, or a bad valid-until time."}})
async def create_manual_quotation(body: ManualQuotationCreate, viewer: BookingViewer):
    """Save a quotation typed by hand (Umrah package or flight). The gateway works out the prices and total."""
    try:
        return service.view(await service.create_manual(viewer, body), viewer)
    except service.QuotationError as error:
        return _refused(error)


def _terms_scope(viewer) -> str | None:
    """Whose terms: an agency owner's agency; Travelian's for a Super Admin or Admin."""
    from app.core.agency_user import agency_id_of

    agency = agency_id_of(viewer)
    if viewer.role not in (("agency_owner",) if agency else ("super_admin", "admin")):
        raise HTTPException(403, "Only the agency owner, or a Travelian admin, can change the quote terms.")
    return agency


@router.get("/terms", response_model=QuoteTerms)
async def get_quote_terms(viewer: BookingViewer):
    """The terms printed on the caller's manual quotations: an agency's own, or Travelian's for back office."""
    from app.core.agency_user import agency_id_of

    return QuoteTerms(quote_terms=await _db(store.quote_terms, agency_id_of(viewer)))


@router.put("/terms", response_model=QuoteTerms)
async def save_quote_terms(body: QuoteTerms, viewer: BookingViewer):
    terms = (body.quote_terms or "").strip() or None
    await _db(store.save_quote_terms, _terms_scope(viewer), terms, viewer.user_id)
    return QuoteTerms(quote_terms=terms)


@router.post("/{quotation_id}/received", response_model=QuotationView, response_model_exclude_none=True,
             responses={422: {"description": "Not a manual quotation, or more than the total."}})
async def record_quotation_received(quotation_id: QuotationId, body: QuotationReceived, viewer: BookingViewer):
    """Note what the customer has paid on a saved manual quotation. Only shown: nothing is posted to a ledger or wallet."""
    quotation = await _changeable(quotation_id, viewer)
    try:
        return service.view(await service.record_received(quotation, body), viewer)
    except service.QuotationError as error:
        return _refused(error)


@router.get("", response_model=QuotationList, response_model_exclude_none=True)
async def list_quotations(viewer: BookingViewer, status: StatusFilter | None = None,
                          q: Annotated[str | None, Query(max_length=80, description="Customer or agency name.")] = None,
                          limit: Annotated[int, Query(ge=1, le=100)] = 50, offset: Annotated[int, Query(ge=0)] = 0):
    """Newest first."""
    from app.core.agency_user import agency_id_of

    agency = agency_id_of(viewer)
    total, items = await _db(store.listing, agency_id=agency, scoped=agency is not None, status=status, q=(q or "").strip() or None,
                             limit=limit, offset=offset)
    return QuotationList(total=total, items=[service.view(item, viewer) for item in items])


@router.get("/summary", response_model=QuotationSummary)
async def quotations_summary(viewer: BookingViewer):
    """For the Search page's 'Quotes pending' card: quotes drafted but not sent or accepted (and still valid), in the caller's scope
    (an agency's own; back office: all). A real zero is `pending: 0`; when this answers an error, the card has no data."""
    from app.core.agency_user import agency_id_of

    agency = agency_id_of(viewer)
    return QuotationSummary(pending=await _db(store.pending_count, agency_id=agency, scoped=agency is not None))


@router.get("/{quotation_id}", response_model=QuotationView, response_model_exclude_none=True)
async def get_quotation(quotation_id: QuotationId, viewer: BookingViewer):
    return service.view(await _mine(quotation_id, viewer), viewer)


@router.post("/{quotation_id}/send", response_model=QuotationView, response_model_exclude_none=True,
             responses={409: {"description": "Already accepted or expired."}})
async def send_quotation(quotation_id: QuotationId, viewer: BookingViewer):
    """Record that it was sent to the customer (the share link and text are served by /share)."""
    quotation = await _changeable(quotation_id, viewer)
    try:
        return service.view(await service.send(quotation), viewer)
    except service.QuotationError as error:
        return _refused(error)


@router.post("/{quotation_id}/revise", response_model=QuotationView, response_model_exclude_none=True,
             responses={409: {"description": "Already accepted, or the fare is gone."}, 422: {"description": "Bad valid-until time."}})
async def revise_quotation(quotation_id: QuotationId, body: QuotationRevise, viewer: BookingViewer):
    """New markup, valid-until time or customer name, and optionally the fare's current price. It goes back to a draft."""
    quotation = await _changeable(quotation_id, viewer)
    try:
        return service.view(await service.revise(quotation, viewer, body), viewer)
    except service.QuotationError as error:
        return _refused(error)


@router.post("/{quotation_id}/accept", response_model=QuotationAccepted, response_model_exclude_none=True,
             responses={409: {"description": "Expired, already accepted, fare gone, or the fare changed (code price_changed: send "
                                             "accept_price_change to accept the new price)."}, 502: {"description": "Supplier failed."}})
async def accept_quotation(quotation_id: QuotationId, body: QuotationAccept, viewer: BookingViewer):
    """The customer said yes: the same flights and fare are searched and repriced now. If the fare changed, it is refused
    until `accept_price_change` is sent. Nothing is saved: the answer carries a fresh search_id and fare_ids to continue with
    the existing hold (reprice, then booking). When the booking exists, record it with POST /quotations/{id}/booking: only then
    is the quotation Accepted."""
    quotation = await _changeable(quotation_id, viewer)
    try:
        return await service.accept(quotation, viewer, body.accept_price_change)
    except service.QuotationError as error:
        return _refused(error)


@router.post("/{quotation_id}/booking", response_model=QuotationView, response_model_exclude_none=True,
             responses={404: {"description": "No such quotation, or no such booking in the caller's scope (booking_not_found)."},
                        409: {"description": "The quotation already became a booking (already_converted), or the booking already "
                                             "belongs to another quotation (booking_already_linked)."},
                        422: {"description": "The booking is not a flight booking of these flights (booking_not_matching)."}})
async def link_quotation_booking(quotation_id: QuotationId, body: QuotationBooking, viewer: BookingViewer):
    """The booking made from this quotation (after accept and the hold): the quotation becomes Accepted and keeps the booking
    reference as `booking_id`. One booking per quotation, once."""
    quotation = await _changeable(quotation_id, viewer)
    try:
        return service.view(await service.link_booking(quotation, viewer, body.booking_id), viewer)
    except service.QuotationError as error:
        return _refused(error)


@router.get("/{quotation_id}/share", response_model=QuotationShare)
async def share_quotation(quotation_id: QuotationId, viewer: BookingViewer):
    """The WhatsApp message text, the wa.me link for it, and the PDF link."""
    return service.share(await _mine(quotation_id, viewer))


def _document(quotation: store.Quotation):
    return quotation_document.document(quotation, service.now())


def _page(quotation: store.Quotation) -> str:
    return documents.html(_document(quotation))


def _html(quotation: store.Quotation) -> Response:
    return respond.html(_document(quotation))


def _pdf(quotation: store.Quotation) -> Response:
    return respond.pdf(_document(quotation), "travelian-quotation.pdf")


def _image(quotation: store.Quotation, page: int) -> Response:
    return respond.png(_document(quotation), "fare-quotation.png", page)


_HTML = {200: {"content": {"text/html": {}}}}
_PNG = {200: {"content": {"image/png": {}}, "headers": {"X-Page-Count": {"schema": {"type": "integer"}}}},
        404: {"description": "No such quotation or page."}}
PageNumber = Annotated[int, Query(ge=1, le=20, description="Which page of the document; X-Page-Count says how many there are.")]


@router.get("/{quotation_id}/document", response_class=Response, responses=_HTML)
async def quotation_page_html(quotation_id: QuotationId, viewer: BookingViewer):
    """The quotation as a web page: the same page as its PDF and image."""
    return await run_in_threadpool(_html, await _mine(quotation_id, viewer))


@router.get("/{quotation_id}/pdf", response_class=Response, responses={200: {"content": {"application/pdf": {}}}})
async def quotation_pdf_file(quotation_id: QuotationId, viewer: BookingViewer):
    return await run_in_threadpool(_pdf, await _mine(quotation_id, viewer))


@router.get("/{quotation_id}/image", response_class=Response, responses=_PNG)
async def quotation_image_file(quotation_id: QuotationId, viewer: BookingViewer, page: PageNumber = 1):
    """One page of the quotation as a PNG (the PDF rasterised)."""
    return await run_in_threadpool(_image, await _mine(quotation_id, viewer), page)


async def _shared(token: str, request: Request) -> store.Quotation:
    if not PUBLIC_LIMIT.allow(_ip(request)):
        raise HTTPException(429, "Too many requests. Try again in a minute.")
    quotation = await _db(store.get_by_token, token)
    if quotation is None:
        raise HTTPException(404, "No such quotation.")
    return quotation


@public_router.get("/{token}", response_model=PublicQuotationView, response_model_exclude_none=True)
async def public_quotation(token: Token, request: Request):
    """What the customer is shown. Nothing but the quotation itself: no supplier, cost, margin or internal ids."""
    return service.public_view(await _shared(token, request))


@public_router.get("/{token}/document", response_class=Response, responses=_HTML)
async def public_quotation_page(token: Token, request: Request):
    return await run_in_threadpool(_html, await _shared(token, request))


@public_router.get("/{token}/pdf", response_class=Response, responses={200: {"content": {"application/pdf": {}}}})
async def public_quotation_pdf(token: Token, request: Request):
    return await run_in_threadpool(_pdf, await _shared(token, request))


@public_router.get("/{token}/image", response_class=Response, responses=_PNG)
async def public_quotation_image(token: Token, request: Request, page: PageNumber = 1):
    return await run_in_threadpool(_image, await _shared(token, request), page)


@public_router.get("/{token}/logo", response_class=Response, responses={200: {"content": {"image/png": {}, "image/jpeg": {}}},
                                                                         404: {"description": "No such quotation, or its sender has no logo."}})
async def public_quotation_logo(token: Token, request: Request):
    """The logo of the agency that made this quotation. Quotes made by Travelian have none."""
    quotation = await _shared(token, request)
    found = await run_in_threadpool(store.logo_of, quotation.id) if quotation.has_logo else None
    if found is None:
        raise HTTPException(404, "No logo.")
    media, content = found
    return Response(content, media_type=media, headers={"Cache-Control": "public, max-age=300", "X-Content-Type-Options": "nosniff"})
