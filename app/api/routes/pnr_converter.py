"""PNR to itinerary (travelian#475), for back office and agency users: pasted booking text in, flights and passengers out,
and the same as an itinerary PDF or PNG, or an invoice PDF with the amounts the agent types. The text and the invoice are
not stored, sent or logged: they can hold passenger names. Only the last invoice number is kept."""

import logging
import re
from datetime import datetime
from typing import Literal
from zoneinfo import ZoneInfo

from fastapi import APIRouter, HTTPException, Response
from fastapi.concurrency import run_in_threadpool
from sqlalchemy.exc import SQLAlchemyError

from app.core.agency_user import BookingViewer, agency_id_of
from app.db import pnr_invoice_numbers
from app.schemas.pnr_converter import PnrConversion, PnrInvoice, PnrInvoiceNumber, PnrText
from app.documents import common as document_common, invoice as invoice_document, respond
from app.services import itinerary_pdf, pnr_converter, pnr_itinerary

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/agent-tools/pnr", tags=["agent tools"],
                   responses={401: {"description": "Not signed in."}, 403: {"description": "Role may not use agent tools."}})


def _travelian_accounts() -> list:
    """Travelian's bank accounts as the checkout shows them, those with a number or IBAN to print."""
    from app.services import public_booking

    return [account for account in public_booking.bank_accounts() if account.account_number or account.iban]


def _now() -> datetime:
    return datetime.now(ZoneInfo("Asia/Karachi"))


async def _convert(text: str) -> PnrConversion:
    try:
        return await run_in_threadpool(pnr_converter.convert, text, _now().date())
    except Exception as error:  # noqa: BLE001 - an exception's message or traceback could hold the pasted text
        logger.error("PNR conversion failed", extra={"exception_type": type(error).__name__})
        raise HTTPException(422, "This text couldn't be read. Paste the flight and passenger lines only.") from None


@router.post("/convert", response_model=PnrConversion, response_model_exclude_none=True)
async def convert_pnr(viewer: BookingViewer, body: PnrText, response: Response):
    """The flights (with duration and layovers), passengers, booking reference and trip type read from the text."""
    response.headers["Cache-Control"] = "no-store"
    return await _convert(body.text)


@router.post(
    "/itinerary", response_class=Response,
    responses={200: {"content": {"application/pdf": {}, "image/png": {}}, "description": "The itinerary."},
               422: {"description": "No flight was found in the text."}},
)
async def pnr_itinerary_file(viewer: BookingViewer, body: PnrText, format: Literal["pdf", "png"] = "pdf"):
    """The converted text as an itinerary PDF or PNG: an agency's carries its own name, logo and contact details."""
    conversion = await _convert(body.text)
    if not conversion.flights:
        raise HTTPException(422, "No flights were found in this text.")
    document = pnr_itinerary.document(conversion)
    if agency_id := agency_id_of(viewer):  # agency roles only; an agency user always has one (BookingViewer)
        await run_in_threadpool(itinerary_pdf.brand_for_agency, document, agency_id)
    content = await run_in_threadpool(pnr_itinerary.render, document, _now(), format)
    name = re.sub(r"[^A-Za-z0-9]", "", conversion.pnr or "") or "flight"
    return Response(content, media_type="image/png" if format == "png" else "application/pdf",
                    headers={"Content-Disposition": f'attachment; filename="{name}-itinerary.{format}"', "Cache-Control": "no-store"})


@router.post("/invoice-number", response_model=PnrInvoiceNumber, responses={503: {"description": "Not available right now."}})
async def next_invoice_number(viewer: BookingViewer, response: Response):
    """The caller's next invoice number (an agency has its own series, Travelian another)."""
    response.headers["Cache-Control"] = "no-store"
    try:
        number = await run_in_threadpool(pnr_invoice_numbers.take, agency_id_of(viewer))
    except SQLAlchemyError:
        logger.error("Invoice number unavailable")
        raise HTTPException(503, "An invoice number can't be given right now. Type one, or try again.") from None
    return PnrInvoiceNumber(invoice_number=f"INV-{number:06d}")


@router.post(
    "/invoice", response_class=Response,
    responses={200: {"content": {"application/pdf": {}}, "description": "The invoice."},
               422: {"description": "No flight was found in the text, or the amounts don't fit."}},
)
async def pnr_invoice_file(viewer: BookingViewer, body: PnrInvoice):
    """An invoice PDF for the converted text. An agency's carries its own name, logo and contact details; Travelian's also
    prints the bank accounts customers pay into. Nothing is recorded in books, wallets or bookings."""
    conversion = await _convert(body.text)
    if not conversion.flights:
        raise HTTPException(422, "No flights were found in this text.")
    document_itinerary = pnr_itinerary.document(conversion)
    agency_id, accounts = agency_id_of(viewer), []
    if not agency_id:  # agencies store no bank details, so only Travelian's invoice has them
        accounts = await run_in_threadpool(_travelian_accounts)

    def document():
        brand = document_common.brand(agency_id)
        return invoice_document.from_pnr(body, conversion, document_itinerary.travelers, brand, accounts, _now(), document_itinerary.pnr)

    name = re.sub(r"[^A-Za-z0-9_-]", "-", body.invoice_number)
    return await run_in_threadpool(lambda: respond.pdf(document(), f"{name}.pdf", "attachment"))