"""PNR to itinerary (travelian#475), for back office and agency users: pasted booking text in, flights and passengers out,
and the same as an itinerary PDF or PNG. Nothing is stored, sent or logged: the text can hold passenger names."""

import logging
import re
from datetime import datetime
from typing import Literal
from zoneinfo import ZoneInfo

from fastapi import APIRouter, HTTPException, Response
from fastapi.concurrency import run_in_threadpool

from app.core.agency_user import BookingViewer, agency_id_of
from app.schemas.pnr_converter import PnrConversion, PnrText
from app.services import itinerary_pdf, pnr_converter, pnr_itinerary

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/agent-tools/pnr", tags=["agent tools"],
                   responses={401: {"description": "Not signed in."}, 403: {"description": "Role may not use agent tools."}})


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
