"""An agency's own wallet: balance and ledger, and paying a held booking from it.

Agency owner and staff, their own agency only (from the verified token). Deposits and corrections are added by Travelian
(Finance); the agency can only spend: paying a booking takes exactly what is due, all or nothing, never below zero.
"""

import logging
from datetime import datetime
from typing import Annotated, Literal

from fastapi import APIRouter, Path
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import JSONResponse
from pydantic import BaseModel

from app.api.routes.agency_dashboard import Viewer
from app.db import agency_wallets as wallets

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/agency", tags=["agency wallet"],
                   responses={403: {"description": "Not an agency user with an active agency."}})


class LedgerEntry(BaseModel):
    at: datetime
    kind: Literal["deposit", "adjustment", "booking_payment"]
    amount_minor: int
    balance_minor: int
    reference: str | None = None
    reason: str | None = None


class WalletView(BaseModel):
    currency: Literal["PKR"] = "PKR"
    balance_minor: int
    entries: list[LedgerEntry]


class WalletPayment(BaseModel):
    amount_minor: int
    balance_minor: int
    payment_status: str


@router.get("/wallet", response_model=WalletView, response_model_exclude_none=True,
            responses={503: {"description": "Wallets are not set up on the server yet."}})
async def agency_wallet(viewer: Viewer):
    try:
        balance, entries = await run_in_threadpool(wallets.agency_statement, viewer.agency_id)
    except wallets.Refused as error:
        return JSONResponse({"detail": error.message, "code": error.code}, status_code=error.status)
    return WalletView(balance_minor=balance, entries=[
        LedgerEntry(at=e.at, kind=e.kind, amount_minor=e.amount_minor, balance_minor=e.balance_minor, reference=e.reference, reason=e.reason)
        for e in reversed(entries)])


@router.post("/bookings/{booking_id}/pay-from-wallet", response_model=WalletPayment,
             responses={404: {"description": "No such booking in this agency."},
                        409: {"description": "Not enough in the wallet, hold expired, nothing due, or booking closed. Nothing was paid."}})
async def pay_from_wallet(viewer: Viewer, booking_id: Annotated[str, Path(max_length=64)]):
    """Pay everything still due on a held booking from the agency wallet."""
    try:
        paid, balance, status = await run_in_threadpool(wallets.pay_booking, viewer.agency_id, booking_id, viewer.user_id)
    except wallets.Refused as error:
        return JSONResponse({"detail": error.message, "code": error.code}, status_code=error.status)
    logger.info("Booking paid from agency wallet", extra={"agency_id": viewer.agency_id, "amount_minor": paid})
    return WalletPayment(amount_minor=paid, balance_minor=balance, payment_status=status)
