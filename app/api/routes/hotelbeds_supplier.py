"""Hotelbeds supplier tools, Super Admin only.

- GET  /v1/admin/suppliers/hotelbeds/status: Hotelbeds' status call (are the keys and host right?).
- POST /v1/admin/suppliers/hotelbeds/bookings/{reference}/cancel {simulate}: cancel a Hotelbeds hotel booking, or only see
  what cancelling would cost (simulate). A real cancellation needs HOTELBEDS_WRITE_ENABLED and is never retried; on the
  live host Hotelbeds may charge for it, as its cancellation policy says.
Raw supplier answers (net prices) are why this is Super Admin only (D23).
"""

from __future__ import annotations

from typing import Annotated, Any

from fastapi import APIRouter, Depends, Path
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field
from starlette.concurrency import run_in_threadpool

from app.core.config import settings
from app.core.field_visibility import BackOfficeUser, require_super_admin
from app.db import hotel_bookings as store
from app.vendors.hotels.hotelbeds.client import HotelbedsError, HotelbedsNotConfigured, HotelbedsWritesDisabled, configured_client

router = APIRouter(
    prefix="/admin/suppliers/hotelbeds",
    tags=["hotelbeds supplier"],
    responses={401: {"description": "Not signed in."}, 403: {"description": "Super Admin only."}},
)
SuperAdmin = Annotated[BackOfficeUser, Depends(require_super_admin)]


class CancelRequest(BaseModel):
    simulate: bool = Field(True, description="True: only Hotelbeds' cancellation terms and charge, nothing changes.")


class SupplierAnswer(BaseModel):
    data: Any


def _error(error: HotelbedsError) -> JSONResponse:
    if isinstance(error, HotelbedsNotConfigured):
        return JSONResponse({"detail": error.public_message, "code": error.error_code}, status_code=503)
    if isinstance(error, HotelbedsWritesDisabled):
        return JSONResponse({"detail": error.public_message, "code": error.error_code}, status_code=409)
    if error.error_code == "timeout":
        return JSONResponse({"detail": "Hotelbeds didn't answer in time. Check the booking before trying again.", "code": "outcome_unknown"},
                            status_code=504)
    return JSONResponse({"detail": error.public_message, "code": error.error_code}, status_code=502)


@router.get("/status", response_model=SupplierAnswer, responses={502: {"description": "Hotelbeds refused."}, 503: {"description": "Not configured."}})
async def status(viewer: SuperAdmin):
    try:
        return SupplierAnswer(data=await configured_client().status())
    except HotelbedsError as error:
        return _error(error)


@router.post("/bookings/{reference}/cancel", response_model=SupplierAnswer,
             responses={404: {"description": "Not a confirmed Hotelbeds booking."}, 409: {"description": "Cancelling is switched off."},
                        502: {"description": "Hotelbeds refused; nothing changed."}, 504: {"description": "Outcome unknown."}})
async def cancel(viewer: SuperAdmin, reference: Annotated[str, Path(max_length=64)], body: CancelRequest):
    """Hotelbeds' answer unchanged. A real cancellation that Hotelbeds confirms marks the booking cancelled."""
    stored = await run_in_threadpool(store.read, reference)
    if stored is None or stored.provider != "hotelbeds" or not stored.supplier_order_id:
        return JSONResponse({"detail": "Not a confirmed Hotelbeds booking.", "code": "not_found"}, status_code=404)
    try:
        answer = await configured_client().cancel(stored.supplier_order_id, simulate=body.simulate, language=settings.hotelbeds_language)
    except HotelbedsError as error:
        return _error(error)
    booking = answer.get("booking") or {}
    if not body.simulate and str(booking.get("status") or "").upper() == "CANCELLED":
        await run_in_threadpool(lambda: store.set_result(
            reference, booking_status="cancelled", issuance_status=stored.issuance_status, supplier_status="cancelled", actor=viewer.user_id,
            action="hotel_booking_cancelled", details={"cancellation_reference": booking.get("cancellationReference")}))
    return SupplierAnswer(data=answer)
