"""An agency's own wallet: balance and ledger, and paying a held booking from it.

Agency owner and staff, their own agency only (from the verified token). Deposits and corrections are added by Travelian
(Finance); the agency can only spend: paying a booking takes exactly what is due, all or nothing, never below zero and never money set
aside for another held booking (travelian#497).
"""

import logging
from datetime import datetime
from typing import Annotated, Literal

from fastapi import APIRouter, BackgroundTasks, Path
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field

from app.api.routes.agency_dashboard import Viewer
from app.core.config import settings
from app.db import agency_wallets as wallets
from app.services import notifications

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
    unpaid_holds_count: int = 0
    unpaid_holds_minor: int = Field(0, description="Still due on running holds.")
    held_minor: int = Field(0, description="Set aside from the balance for running holds (never more than the balance).")
    available_minor: int = Field(description="Balance less what is set aside: what can be spent on something else.")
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
        summaries = await run_in_threadpool(wallets.holds_summary, {viewer.agency_id: balance}, viewer.agency_id)
    except wallets.Refused as error:
        return JSONResponse({"detail": error.message, "code": error.code}, status_code=error.status)
    holds = summaries.get(viewer.agency_id, wallets.Holds())
    return WalletView(balance_minor=balance, unpaid_holds_count=holds.count, unpaid_holds_minor=holds.due_minor,
                      held_minor=holds.held_minor, available_minor=balance - holds.held_minor, entries=[
        LedgerEntry(at=e.at, kind=e.kind, amount_minor=e.amount_minor, balance_minor=e.balance_minor, reference=e.reference, reason=e.reason)
        for e in reversed(entries)])


@router.post("/bookings/{booking_id}/pay-from-wallet", response_model=WalletPayment,
             responses={404: {"description": "No such booking in this agency."},
                        409: {"description": "Not enough available in the wallet, hold expired, nothing due, or booking closed. Nothing was paid."}})
async def pay_from_wallet(viewer: Viewer, booking_id: Annotated[str, Path(max_length=64)], background: BackgroundTasks):
    """Pay everything still due on a held booking from the agency wallet."""
    try:
        paid, balance, status = await run_in_threadpool(wallets.pay_booking, viewer.agency_id, booking_id, viewer.user_id)
    except wallets.Refused as error:
        return JSONResponse({"detail": error.message, "code": error.code}, status_code=error.status)
    logger.info("Booking paid from agency wallet", extra={"agency_id": viewer.agency_id, "amount_minor": paid})
    if settings.agency_wallet_payment_alerts:
        background.add_task(notifications.agency_wallet_payment, agency_id=viewer.agency_id, reference=booking_id,
                            amount_minor=paid, balance_minor=balance)
    return WalletPayment(amount_minor=paid, balance_minor=balance, payment_status=status)


class AccountEntry(BaseModel):
    at: datetime
    kind: Literal["booking", "payment", "cancellation", "refund"]
    reference: str
    note: str | None = None
    debit_minor: int
    credit_minor: int
    balance_minor: int
    pnrs: list[str] = Field(default_factory=list, description="The booking's PNR and final PNR, for searching.")
    passengers: list[str] = Field(default_factory=list, description="Passenger names, for searching.")
    ticket_numbers: list[str] = Field(default_factory=list)


class AccountLedger(BaseModel):
    currency: Literal["PKR"] = "PKR"
    billed_minor: int
    paid_minor: int
    balance_minor: int
    entries: list[AccountEntry]


@router.get("/ledger", response_model=AccountLedger, response_model_exclude_none=True)
async def agency_account_ledger(viewer: Viewer):
    """The agency's complete account with Travelian, newest first: bookings charged, payments, cancellations and refunds,
    with a running balance (what is owed; a minus is owed to the agency). Never cost, margin or supplier data."""
    rows = await run_in_threadpool(wallets.account_ledger, viewer.agency_id)
    entries = [AccountEntry(**row) for row in rows]
    return AccountLedger(billed_minor=sum(e.debit_minor for e in entries if e.kind == "booking"),
                         paid_minor=sum(e.credit_minor for e in entries if e.kind == "payment"),
                         balance_minor=entries[-1].balance_minor if entries else 0, entries=list(reversed(entries)))
