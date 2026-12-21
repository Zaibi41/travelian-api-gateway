"""An agency pays Travelian by bank transfer and sends the receipt (frontend issue 381, phase 1: manual transfer).

Agency owner and staff, their own agency only (from the verified token; never from the request). Nothing is credited when a
deposit is sent: it waits as Pending until Finance approves it (admin_deposits.py). B2C customers have no wallet and no
access here (403). The receipt is a private file: only a 5-minute signed link opens it, and only for the agency's own deposit.
Agencies see Travelian's active receiving accounts with bank, account title and number or IBAN only: never QR images or
anything internal.
"""

import logging
from datetime import date, datetime
from typing import Annotated, Literal

from fastapi import APIRouter, Path, Query
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field

from app.api.routes.agency_dashboard import Viewer
from app.db import agency_deposits as deposits, finance
from app.services import deposit_receipt, notifications
from app.services.payment_proof import ProofError

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/agency", tags=["agency deposits"],
                   responses={403: {"description": "Not an agency user with an active agency."}})
DepositId = Annotated[str, Path(max_length=36)]


def _refused(error: finance.FinanceRefused | ProofError) -> JSONResponse:
    return JSONResponse({"detail": error.message, "code": error.code}, status_code=error.status)


class AgencyDepositAccount(BaseModel):
    id: str
    method: str
    label: str
    bank_name: str | None = None
    account_title: str | None = None
    account_number: str | None = None
    iban: str | None = None


class AgencyDepositAccountList(BaseModel):
    accounts: list[AgencyDepositAccount]


@router.get("/deposit-accounts", response_model=AgencyDepositAccountList, response_model_exclude_none=True)
async def deposit_accounts(viewer: Viewer):
    """Travelian's active receiving accounts, to say where to send the money and which one was paid."""
    found = await run_in_threadpool(deposits.receiving_accounts)
    return AgencyDepositAccountList(accounts=[AgencyDepositAccount(id=a.id, method=a.method, label=a.label, bank_name=a.bank_name,
                                                       account_title=a.account_title, account_number=a.account_number, iban=a.iban)
                                        for a in found])


class DepositReceiptUploadRequest(BaseModel):
    content_type: Literal["image/jpeg", "image/png", "image/webp", "application/pdf"]


class DepositReceiptUpload(BaseModel):
    url: str
    fields: dict[str, str]
    asset_key: str
    max_bytes: int


@router.post("/deposits/receipt-upload", response_model=DepositReceiptUpload, responses={422: {}, 503: {}})
async def receipt_upload(viewer: Viewer, body: DepositReceiptUploadRequest):
    """A one-time signed upload (10 minutes) for the receipt: JPG, PNG, WebP or PDF, at most 5 MB, private."""
    try:
        signed = await run_in_threadpool(deposit_receipt.sign_upload, viewer.agency_id, body.content_type)
    except ProofError as error:
        return _refused(error)
    return DepositReceiptUpload(url=signed.url, fields=signed.fields, asset_key=signed.asset_key, max_bytes=signed.max_bytes)


class AgencyDepositView(BaseModel):
    id: str
    status: Literal["pending", "approved", "rejected"]
    amount_minor: int
    currency: Literal["PKR"] = "PKR"
    paid_on: date
    reference: str
    note: str | None = None
    account_id: str
    account_label: str
    bank_name: str | None = None
    account_title: str | None = None
    submitted_at: datetime
    reviewed_at: datetime | None = None
    rejection_reason: str | None = None
    has_receipt: bool = True


def _view(d: deposits.Deposit) -> AgencyDepositView:
    return AgencyDepositView(id=d.id, status=d.status, amount_minor=d.amount_minor, paid_on=d.paid_on, reference=d.reference, note=d.note,  # type: ignore[arg-type]
                       account_id=d.account_id, account_label=d.account_label, bank_name=d.bank_name, account_title=d.account_title,
                       submitted_at=d.created_at, reviewed_at=d.reviewed_at, rejection_reason=d.rejection_reason)


class AgencyDepositRequest(BaseModel):
    account_id: str = Field(max_length=36, description="One of the accounts from GET /agency/deposit-accounts.")
    amount_minor: int = Field(gt=0, le=deposits.MAX_AMOUNT_MINOR, description="Integer paisa.")
    paid_on: date
    reference: str = Field(min_length=1, max_length=120, description="Transaction ID or slip number.")
    note: str | None = Field(None, max_length=500)
    receipt_key: str = Field(max_length=300, description="asset_key from the receipt upload.")


class AgencyDepositSaved(BaseModel):
    deposit: AgencyDepositView
    possible_duplicates: list[AgencyDepositView] = Field(description="This agency's earlier deposits with the same reference, or the same amount, "
                                                               "account and date. A warning only: the deposit is saved either way.")


@router.post("/deposits", response_model=AgencyDepositSaved, response_model_exclude_none=True, status_code=201,
             responses={409: {"description": "That receipt file was already used."}, 422: {}, 503: {}})
async def submit_deposit(viewer: Viewer, body: AgencyDepositRequest):
    """Send a manual-transfer deposit for approval. Saved as Pending; the wallet does not change until Finance approves."""
    try:
        kind, size = await run_in_threadpool(deposit_receipt.inspect, body.receipt_key, viewer.agency_id)
        saved, similar = await run_in_threadpool(lambda: deposits.submit(
            finance.Actor(viewer.user_id, viewer.role), viewer.agency_id, account_id=body.account_id, amount_minor=body.amount_minor,
            paid_on=body.paid_on, reference=body.reference, note=body.note, receipt_key=body.receipt_key, receipt_type=kind, receipt_size=size))
    except (ProofError, finance.FinanceRefused) as error:
        return _refused(error)
    await notifications.agency_deposit_submitted(deposit_id=saved.id, agency_name=saved.agency_name, amount_minor=saved.amount_minor,
                                                 reference=saved.reference)
    return AgencyDepositSaved(deposit=_view(saved), possible_duplicates=[_view(d) for d in similar])


@router.get("/deposits/duplicate-check", response_model=list[AgencyDepositView], response_model_exclude_none=True)
async def duplicate_check(viewer: Viewer, reference: Annotated[str, Query(min_length=1, max_length=120)], amount_minor: Annotated[int, Query(gt=0)],
                          account_id: Annotated[str, Query(max_length=36)], paid_on: date):
    """Before saving: this agency's deposits with the same reference, or the same amount, account and date (empty: none)."""
    try:
        found = await run_in_threadpool(deposits.check_duplicates, viewer.agency_id, reference=reference, amount_minor=amount_minor,
                                        account_id=account_id, paid_on=paid_on)
    except finance.FinanceRefused as error:
        return _refused(error)
    return [_view(d) for d in found]


class AgencyDepositList(BaseModel):
    items: list[AgencyDepositView]
    total: int


@router.get("/deposits", response_model=AgencyDepositList, response_model_exclude_none=True)
async def my_deposits(viewer: Viewer, status: Literal["pending", "approved", "rejected"] | None = None,
                      limit: Annotated[int, Query(ge=1, le=100)] = 50, offset: Annotated[int, Query(ge=0)] = 0):
    """This agency's deposits, newest first."""
    try:
        items, total = await run_in_threadpool(deposits.agency_list, viewer.agency_id, status, limit, offset)
    except finance.FinanceRefused as error:
        return _refused(error)
    return AgencyDepositList(items=[_view(d) for d in items], total=total)


@router.get("/deposits/{deposit_id}", response_model=AgencyDepositView, response_model_exclude_none=True, responses={404: {}})
async def my_deposit(viewer: Viewer, deposit_id: DepositId):
    try:
        return _view(await run_in_threadpool(deposits.agency_get, viewer.agency_id, deposit_id))
    except finance.FinanceRefused as error:
        return _refused(error)


class DepositReceiptLink(BaseModel):
    url: str
    expires_in_seconds: int


@router.get("/deposits/{deposit_id}/receipt-link", response_model=DepositReceiptLink, responses={404: {}, 503: {}})
async def my_receipt_link(viewer: Viewer, deposit_id: DepositId):
    """A signed link to the receipt, valid for 5 minutes. Only the agency's own deposit; another agency's is 404."""
    try:
        deposit = await run_in_threadpool(deposits.agency_get, viewer.agency_id, deposit_id)
        url = await run_in_threadpool(deposit_receipt.signed_link, deposit.receipt_key, viewer.agency_id)
    except (ProofError, finance.FinanceRefused) as error:
        return _refused(error)
    return DepositReceiptLink(url=url, expires_in_seconds=deposit_receipt.LINK_SECONDS)
