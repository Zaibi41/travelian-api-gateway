"""Finance > Deposits: the queue of agency deposits, and approving or rejecting them (frontend issue 381).

Who: `require_finance` (Super Admin always; Admin and Staff only when granted the finance action). The person who
submitted a deposit can never approve or reject it. Approval credits exactly the submitted amount to the agency wallet
and is final; a mistake is fixed with a wallet correction entry. Money is integer paisa.
"""

import logging
from datetime import date, datetime
from typing import Annotated, Literal

from fastapi import APIRouter, Depends, HTTPException, Query
from fastapi import Path as PathParam
from pydantic import BaseModel, Field
from starlette.concurrency import run_in_threadpool

from app.api.routes.agency_deposits import DepositReceiptLink
from app.core.field_visibility import BackOfficeUser, require_finance
from app.db import agency_deposits as deposits, finance as store
from app.services import deposit_receipt, notifications
from app.services.payment_proof import ProofError

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/admin/finance/deposits", tags=["admin finance deposits"],
                   responses={403: {"description": "Needs the Finance permission, or the deposit was submitted by you."},
                              503: {"description": "Database not available."}})
Finance = Annotated[BackOfficeUser, Depends(require_finance)]
DepositId = Annotated[str, PathParam(max_length=36)]


async def _call(fn, *args, **kwargs):
    try:
        return await run_in_threadpool(lambda: fn(*args, **kwargs))
    except store.FinanceRefused as error:
        raise HTTPException(error.status, error.message, headers={"X-Error-Code": error.code}) from None
    except ProofError as error:
        raise HTTPException(error.status, error.message, headers={"X-Error-Code": error.code}) from None


class AdminDeposit(BaseModel):
    id: str
    status: Literal["pending", "approved", "rejected"]
    agency_id: str
    agency_name: str
    amount_minor: int
    currency: Literal["PKR"] = "PKR"
    paid_on: date
    reference: str
    note: str | None = None
    account_id: str
    account_label: str
    bank_name: str | None = None
    account_title: str | None = None
    submitted_by_user_id: str
    submitted_by_name: str | None = None
    submitted_at: datetime
    reviewed_by_name: str | None = None
    reviewed_at: datetime | None = None
    rejection_reason: str | None = None
    wallet_entry_id: str | None = None
    receipt_type: str
    receipt_size: int


def _view(d: deposits.Deposit) -> AdminDeposit:
    return AdminDeposit(id=d.id, status=d.status, agency_id=d.agency_id, agency_name=d.agency_name, amount_minor=d.amount_minor,  # type: ignore[arg-type]
                        paid_on=d.paid_on, reference=d.reference, note=d.note, account_id=d.account_id, account_label=d.account_label,
                        bank_name=d.bank_name, account_title=d.account_title, submitted_by_user_id=d.submitted_by_user_id,
                        submitted_by_name=d.submitted_by_name, submitted_at=d.created_at, reviewed_by_name=d.reviewed_by_name,
                        reviewed_at=d.reviewed_at, rejection_reason=d.rejection_reason, wallet_entry_id=d.wallet_entry_id,
                        receipt_type=d.receipt_type, receipt_size=d.receipt_size)


class AdminDepositList(BaseModel):
    items: list[AdminDeposit]
    total: int
    pending_count: int = Field(description="All pending deposits, whatever the filters.")


@router.get("", response_model=AdminDepositList, response_model_exclude_none=True)
async def deposit_queue(viewer: Finance, status: Literal["pending", "approved", "rejected"] | None = None,
                        agency_id: Annotated[str | None, Query(max_length=128)] = None,
                        account_id: Annotated[str | None, Query(max_length=36)] = None,
                        date_from: date | None = None, date_to: date | None = None,
                        q: Annotated[str | None, Query(max_length=120, description="Search by reference.")] = None,
                        limit: Annotated[int, Query(ge=1, le=200)] = 50, offset: Annotated[int, Query(ge=0)] = 0):
    """The queue: pending ones first (oldest waiting first), then the rest newest first. Dates filter the payment date."""
    items, total = await _call(deposits.admin_list, status=status, agency_id=agency_id, account_id=account_id, date_from=date_from,
                               date_to=date_to, search=q, limit=limit, offset=offset)
    pending = await _call(deposits.pending_count)
    return AdminDepositList(items=[_view(d) for d in items], total=total, pending_count=pending)


class PendingDepositCount(BaseModel):
    pending: int


@router.get("/pending-count", response_model=PendingDepositCount)
async def pending_count(viewer: Finance):
    """How many deposits wait for a decision (a real zero is a real zero; an error means no data)."""
    return PendingDepositCount(pending=await _call(deposits.pending_count))


class AdminDepositDetail(BaseModel):
    deposit: AdminDeposit
    possible_duplicates: list[AdminDeposit] = Field(description="Other deposits, from any agency, with the same reference, or the same "
                                                                "amount, account and date.")


@router.get("/{deposit_id}", response_model=AdminDepositDetail, response_model_exclude_none=True, responses={404: {}})
async def deposit_detail(viewer: Finance, deposit_id: DepositId):
    deposit, similar = await _call(deposits.admin_get, deposit_id)
    return AdminDepositDetail(deposit=_view(deposit), possible_duplicates=[_view(d) for d in similar])


@router.get("/{deposit_id}/receipt-link", response_model=DepositReceiptLink, responses={404: {}, 503: {}})
async def receipt_link(viewer: Finance, deposit_id: DepositId):
    """A signed link to the receipt, valid for 5 minutes."""
    deposit, _ = await _call(deposits.admin_get, deposit_id)
    return DepositReceiptLink(url=await _call(deposit_receipt.signed_link, deposit.receipt_key), expires_in_seconds=deposit_receipt.LINK_SECONDS)


def _actor(viewer: BackOfficeUser) -> store.Actor:
    return store.Actor(viewer.user_id, viewer.role)


@router.post("/{deposit_id}/approve", response_model=AdminDeposit, response_model_exclude_none=True,
             responses={403: {}, 404: {}, 409: {"description": "Already approved or rejected."}})
async def approve_deposit(viewer: Finance, deposit_id: DepositId):
    """Credit exactly the submitted amount to the agency wallet (kind Deposit) and mark the deposit approved, in one transaction.
    Final: there is no undo. Refused for the person who submitted it, and when it was already decided."""
    done = await _call(deposits.approve, _actor(viewer), deposit_id)
    await notifications.agency_deposit_reviewed(to=done.submitted_by_email, approved=True, amount_minor=done.amount_minor,
                                                reference=done.reference, reason=None)
    return _view(done)


class DepositRejectRequest(BaseModel):
    reason: str = Field(min_length=1, max_length=500, description="Shown to the agency.")


@router.post("/{deposit_id}/reject", response_model=AdminDeposit, response_model_exclude_none=True,
             responses={403: {}, 404: {}, 409: {"description": "Already approved or rejected."}, 422: {"description": "A reason is required."}})
async def reject_deposit(viewer: Finance, body: DepositRejectRequest, deposit_id: DepositId):
    done = await _call(deposits.reject, _actor(viewer), deposit_id, body.reason)
    await notifications.agency_deposit_reviewed(to=done.submitted_by_email, approved=False, amount_minor=done.amount_minor,
                                                reference=done.reference, reason=done.rejection_reason)
    return _view(done)
