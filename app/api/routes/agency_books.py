"""An agency's own back office (travelian#443): ticket sales, expenses, accounts and ledger, customer dues.

/agency/books/...: agency users, their own agency only (from the verified token). The owner may use every screen; staff
only the ones the owner switched on. /admin/agencies/{agency_id}/books/...: Super Admin, read only.
Travelian's providers, supplier cost and margin are never read here: "supplier" and "cost" are what the agency typed.
"""

from datetime import date, datetime
from typing import Annotated, Literal

from fastapi import APIRouter, Depends, HTTPException, Path, Query, Response
from fastapi.concurrency import run_in_threadpool
from pydantic import BaseModel, Field
from sqlalchemy import text

from app.api.routes.agency_dashboard import AgencyViewer, Viewer, _read_bookings
from app.core.field_visibility import NONE, BackOfficeUser, require_super_admin
from app.db import agencies, agency_books as store
from app.services import admin_bookings as bookings_service, agency_books as service, expense_receipt
from app.services.payment_proof import ProofError

Menu = Literal["ticket_sales", "expenses", "accounts", "customer_dues"]
Report = Literal["ticket-sales", "expenses", "ledger", "customer-dues"]
RowId = Annotated[str, Path(min_length=36, max_length=36)]
Amount = Annotated[int, Field(ge=0, le=store.MAX_AMOUNT_MINOR)]

router = APIRouter(prefix="/agency/books", tags=["agency books"],
                   responses={403: {"description": "Not an agency user, or the owner hasn't given access to this screen."},
                              404: {}, 409: {}, 422: {}})


async def _call(fn, *args, **kwargs):
    try:
        return await run_in_threadpool(fn, *args, **kwargs)
    except (store.Refused, ProofError) as error:
        raise HTTPException(error.status, error.message) from None


def _menus(viewer: AgencyViewer) -> dict[str, bool]:
    """Users > Roles can switch Finance off for agency roles (it only takes access away); then the owner's ticks."""
    with agencies.application_engine().begin() as connection:
        finance = connection.scalar(text("SELECT m.level FROM role_module_access m JOIN roles r ON r.id = m.role_id"
                                         " WHERE r.name = :r AND m.module = 'finance'"), {"r": viewer.role})
    if finance is None:
        return dict.fromkeys(store.MENUS, False)
    return store.access(viewer.agency_id, viewer.user_id, viewer.role)


async def require(viewer: AgencyViewer, *menus: str) -> None:
    """The viewer may use at least one of these screens."""
    allowed = await run_in_threadpool(_menus, viewer)
    if not any(allowed[menu] for menu in menus):
        raise HTTPException(403, "Ask your agency owner for access to this page.")


async def _has_accounts(viewer: AgencyViewer) -> bool:
    return (await run_in_threadpool(_menus, viewer))["accounts"]


# ---------- shapes ----------

class BooksAccess(BaseModel):
    ticket_sales: bool
    expenses: bool
    accounts: bool
    customer_dues: bool


class BooksStaffAccess(BooksAccess):
    user_id: str
    name: str
    email: str | None = None


class BooksStaffAccessList(BaseModel):
    items: list[BooksStaffAccess]


class BooksAccount(BaseModel):
    id: str
    kind: Literal["cash", "bank", "wallet"]
    name: str
    active: bool
    opening_balance_minor: int
    balance_minor: int
    read_only: bool


class BooksAccountList(BaseModel):
    items: list[BooksAccount]


class BooksAccountChoice(BaseModel):
    id: str = Field(description='"cash": the agency has no cash account switched on; money received on a sale may still go to Cash.')
    name: str
    kind: Literal["cash", "bank"]


class BooksOptions(BaseModel):
    accounts: list[BooksAccountChoice]
    categories: list[str]


class BooksNewAccount(BaseModel):
    kind: Literal["cash", "bank"]
    name: str = Field(max_length=120)
    opening_balance_minor: int = 0


class BooksAccountChange(BaseModel):
    name: str = Field(max_length=120)
    opening_balance_minor: int
    active: bool


class BooksLedgerRow(BaseModel):
    id: str | None
    date: date
    account_name: str
    kind: str
    description: str
    in_minor: int
    out_minor: int
    balance_minor: int
    voidable: bool


class BooksLedger(BaseModel):
    opening_minor: int
    in_minor: int
    out_minor: int
    closing_minor: int
    entries: list[BooksLedgerRow]


class BooksMoneyEntry(BaseModel):
    kind: Literal["money_in", "money_out"]
    account_id: str = Field(max_length=36)
    amount_minor: Amount
    entry_date: date
    description: str = Field(max_length=500)


class BooksReason(BaseModel):
    reason: str = Field(max_length=500)


class BooksSaleFields(BaseModel):
    sold_on: date
    passenger_name: str = Field(max_length=200)
    customer_person_id: str | None = Field(None, max_length=36)
    passengers: int = 1
    route: str | None = Field(None, max_length=200)
    airline: str | None = Field(None, max_length=120)
    pnr: str | None = Field(None, max_length=40)
    ticket_number: str | None = Field(None, max_length=120)
    travel_date: date | None = None
    trip_type: Literal["one_way", "return"] | None = Field(None, description="travelian#565. return needs return_date.")
    return_date: date | None = None
    supplier_name: str | None = Field(None, max_length=120)
    sale_minor: Amount
    cost_minor: Amount | None = None
    note: str | None = Field(None, max_length=500)


class BooksNewSale(BooksSaleFields):
    booking_reference: str | None = Field(None, max_length=64)
    received_minor: Amount = 0
    account_id: str | None = Field(None, max_length=36)
    cash_note: str | None = Field(None, max_length=200, description="Kept only when the money went into a cash account.")


class BooksCashReceipt(BaseModel):
    entry_date: date
    amount_minor: int
    account_name: str
    note: str | None = None


class BooksSale(BooksSaleFields):
    id: str
    number: int
    booking_reference: str | None = None
    customer_name: str | None = None
    customer_phone: str | None = None
    received_minor: int
    due_minor: int
    profit_minor: int | None = None
    cash_receipts: list[BooksCashReceipt] = Field(default_factory=list)


class BooksSaleList(BaseModel):
    items: list[BooksSale]
    sale_minor: int
    received_minor: int
    due_minor: int


class BooksDue(BooksSale):
    days_outstanding: int


class BooksDueList(BaseModel):
    items: list[BooksDue]
    due_minor: int


class BooksPayment(BaseModel):
    amount_minor: Amount
    account_id: str = Field(max_length=36)
    received_on: date
    note: str | None = Field(None, max_length=500)


class BooksOwnBooking(BaseModel):
    """A Travelian booking of this agency, to fill a ticket sale from. price_minor is what the agency paid."""

    reference: str
    created_at: datetime | None
    customer_name: str | None = None
    route: str | None = None
    airline: str | None = None
    pnr: str | None = None
    travel_date: date | None = None
    passengers: int
    price_minor: int | None = None


class BooksOwnBookingList(BaseModel):
    items: list[BooksOwnBooking]


class BooksExpense(BaseModel):
    id: str
    spent_on: date
    category: str
    amount_minor: int
    account_id: str
    account_name: str
    note: str | None = None
    has_receipt: bool


class BooksExpenseList(BaseModel):
    items: list[BooksExpense]
    total_minor: int


class BooksExpenseInput(BaseModel):
    spent_on: date
    category: str = Field(max_length=16)
    amount_minor: Amount
    account_id: str = Field(max_length=36)
    note: str | None = Field(None, max_length=500)
    receipt_key: str | None = Field(None, max_length=300)


class BooksSaved(BaseModel):
    id: str


class BooksReceiptUploadRequest(BaseModel):
    content_type: str = Field(max_length=64)


class BooksReceiptUpload(BaseModel):
    url: str
    fields: dict[str, str]
    asset_key: str
    max_bytes: int


class BooksLink(BaseModel):
    url: str


def _sale_list(rows: list[dict]) -> BooksSaleList:
    return BooksSaleList(items=rows, **{k: sum(r[k] for r in rows) for k in ("sale_minor", "received_minor", "due_minor")})


def _expense_list(rows: list[dict]) -> BooksExpenseList:
    items = [BooksExpense(id=r["id"], spent_on=r["entry_date"], category=r["category"], amount_minor=r["amount_minor"],
                     account_id=r["account_id"], account_name=r["account_name"], note=r["description"], has_receipt=r["has_receipt"])
             for r in rows]
    return BooksExpenseList(items=items, total_minor=sum(e.amount_minor for e in items))


def _due_list(rows: list[dict]) -> BooksDueList:
    return BooksDueList(items=rows, due_minor=sum(r["due_minor"] for r in rows))


MEDIA = {"xlsx": "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet", "pdf": "application/pdf"}


# ---------- access ----------

@router.get("/access", response_model=BooksAccess)
async def my_access(viewer: Viewer):
    return BooksAccess(**await run_in_threadpool(_menus, viewer))


def _owner(viewer: AgencyViewer) -> None:
    if viewer.role != "agency_owner":
        raise HTTPException(403, "Only the agency owner can change staff access.")


@router.get("/staff-access", response_model=BooksStaffAccessList)
async def staff_access(viewer: Viewer):
    _owner(viewer)
    return BooksStaffAccessList(items=await _call(store.staff_access, viewer.agency_id))


@router.put("/staff-access/{user_id}", response_model=BooksStaffAccessList)
async def set_staff_access(viewer: Viewer, body: BooksAccess, user_id: RowId):
    _owner(viewer)
    await _call(store.set_staff_access, viewer.agency_id, viewer.user_id, user_id, body.model_dump())
    return BooksStaffAccessList(items=await _call(store.staff_access, viewer.agency_id))


# ---------- accounts and ledger ----------

@router.get("/options", response_model=BooksOptions)
async def options(viewer: Viewer):
    """Account names (no balances) and expense categories, for the forms on any of the four screens. Cash is always among
    the accounts (travelian#546); the "cash" choice is only for money received on a ticket sale."""
    await require(viewer, *store.MENUS)
    rows = await _call(store.accounts, viewer.agency_id)
    choices = [BooksAccountChoice(id=a["id"], name=a["name"], kind=a["kind"]) for a in rows if a["active"]]
    if not any(c.kind == "cash" for c in choices):
        choices.append(BooksAccountChoice(id=store.CASH_CHOICE, name="Cash", kind="cash"))
    return BooksOptions(accounts=choices, categories=list(store.CATEGORIES))


@router.get("/accounts", response_model=BooksAccountList)
async def accounts(viewer: Viewer):
    await require(viewer, "accounts")
    return BooksAccountList(items=await _call(service.account_list, viewer.agency_id))


@router.post("/accounts", response_model=BooksSaved, status_code=201)
async def add_account(viewer: Viewer, body: BooksNewAccount):
    await require(viewer, "accounts")
    return BooksSaved(id=await _call(store.add_account, viewer.agency_id, viewer.user_id, **body.model_dump()))


@router.put("/accounts/{account_id}", response_model=BooksSaved)
async def update_account(viewer: Viewer, body: BooksAccountChange, account_id: RowId):
    await require(viewer, "accounts")
    await _call(store.update_account, viewer.agency_id, account_id, **body.model_dump())
    return BooksSaved(id=account_id)


@router.get("/ledger", response_model=BooksLedger)
async def ledger(viewer: Viewer, account_id: Annotated[str | None, Query(max_length=36)] = None,
                 date_from: date | None = None, date_to: date | None = None):
    await require(viewer, "accounts")
    return BooksLedger(**await _call(service.ledger, viewer.agency_id, account_id, date_from, date_to))


@router.post("/entries", response_model=BooksSaved, status_code=201)
async def add_money(viewer: Viewer, body: BooksMoneyEntry):
    await require(viewer, "accounts")
    return BooksSaved(id=await _call(store.add_money, viewer.agency_id, viewer.user_id, **body.model_dump()))


@router.post("/entries/{entry_id}/void", response_model=BooksSaved)
async def void_entry(viewer: Viewer, body: BooksReason, entry_id: RowId):
    """Voiding an entry needs the screen it belongs to (or Accounts & Ledgers)."""
    row = await _call(store.entry, viewer.agency_id, entry_id)
    screens = {"expense": ("expenses",), "sale_receipt": ("ticket_sales", "customer_dues")}.get(row["kind"], ())
    await require(viewer, "accounts", *screens)
    await _call(store.void_entry, viewer.agency_id, entry_id, body.reason)
    return BooksSaved(id=entry_id)


# ---------- ticket sales ----------

def _own_bookings(viewer: AgencyViewer) -> list[BooksOwnBooking]:
    rows = [b for b in _read_bookings(viewer) if b.status not in ("cancelled", "expired", "hold_unrecorded")]
    with agencies.application_engine().begin() as connection:
        counts = dict(connection.execute(text(
            "SELECT b.reference, count(*) FROM booking_travelers t JOIN bookings b ON b.id = t.booking_id"
            " WHERE b.reference = ANY(:r) GROUP BY b.reference"), {"r": [b.booking_id for b in rows]}).all())
    hidden = BackOfficeUser(user_id=viewer.user_id, role=viewer.role, visibility=NONE, actions=frozenset())
    out = []
    for b in sorted(rows, key=lambda row: (row.created_at is not None, row.created_at), reverse=True):
        departure = str((b.itinerary or [{}])[0].get("departure_local") or "")[:10]
        try:
            travel_date = date.fromisoformat(departure)
        except ValueError:
            travel_date = None
        out.append(BooksOwnBooking(reference=b.booking_id, created_at=b.created_at, customer_name=b.customer_name,
                              route=bookings_service.route_of(b.itinerary), airline=bookings_service.airline_of(b.itinerary).get("airline_name"),
                              pnr=bookings_service.visible_pnr(b, hidden.visibility), travel_date=travel_date,
                              passengers=counts.get(b.booking_id) or 1,
                              price_minor=b.total_minor if (b.currency or "PKR") == "PKR" else None))
    return out


@router.get("/bookings", response_model=BooksOwnBookingList)
async def own_bookings(viewer: Viewer):
    """The agency's Travelian bookings not yet entered as a ticket sale."""
    await require(viewer, "ticket_sales")
    entered = await _call(store.entered_bookings, viewer.agency_id)
    return BooksOwnBookingList(items=[b for b in await run_in_threadpool(_own_bookings, viewer) if b.reference not in entered])


@router.get("/sales", response_model=BooksSaleList)
async def sales(viewer: Viewer, date_from: date | None = None, date_to: date | None = None):
    await require(viewer, "ticket_sales")
    return _sale_list(await _call(store.sales, viewer.agency_id, date_from=date_from, date_to=date_to))


@router.post("/sales", response_model=BooksSale, status_code=201)
async def add_sale(viewer: Viewer, body: BooksNewSale):
    await require(viewer, "ticket_sales")
    reference = body.booking_reference
    if reference and reference not in {b.reference for b in await run_in_threadpool(_own_bookings, viewer)}:
        raise HTTPException(422, "Choose one of your bookings.")
    values = body.model_dump(exclude={"booking_reference", "received_minor", "account_id", "cash_note"})
    sale_id = await _call(store.add_sale, viewer.agency_id, viewer.user_id, values, booking_reference=reference,
                          received_minor=body.received_minor, account_id=body.account_id, cash_note=body.cash_note,
                          may_switch_on_cash=await _has_accounts(viewer))
    return BooksSale(**await _call(store.sale, viewer.agency_id, sale_id))


@router.put("/sales/{sale_id}", response_model=BooksSale)
async def update_sale(viewer: Viewer, body: BooksSaleFields, sale_id: RowId):
    await require(viewer, "ticket_sales")
    await _call(store.update_sale, viewer.agency_id, sale_id, body.model_dump())
    return BooksSale(**await _call(store.sale, viewer.agency_id, sale_id))


@router.post("/sales/{sale_id}/void", response_model=BooksSaved)
async def void_sale(viewer: Viewer, body: BooksReason, sale_id: RowId):
    await require(viewer, "ticket_sales")
    await _call(store.void_sale, viewer.agency_id, sale_id, body.reason)
    return BooksSaved(id=sale_id)


@router.post("/sales/{sale_id}/payments", response_model=BooksSale, status_code=201)
async def receive(viewer: Viewer, body: BooksPayment, sale_id: RowId):
    await require(viewer, "ticket_sales", "customer_dues")
    await _call(store.receive, viewer.agency_id, viewer.user_id, sale_id, **body.model_dump(), may_switch_on_cash=await _has_accounts(viewer))
    return BooksSale(**await _call(store.sale, viewer.agency_id, sale_id))


@router.get("/dues", response_model=BooksDueList)
async def dues(viewer: Viewer):
    await require(viewer, "customer_dues")
    return _due_list(await _call(store.dues, viewer.agency_id))


# ---------- expenses ----------

@router.get("/expenses", response_model=BooksExpenseList)
async def expenses(viewer: Viewer, date_from: date | None = None, date_to: date | None = None):
    await require(viewer, "expenses")
    return _expense_list(await _call(store.expenses, viewer.agency_id, date_from=date_from, date_to=date_to))


@router.post("/expenses", response_model=BooksSaved, status_code=201)
async def add_expense(viewer: Viewer, body: BooksExpenseInput):
    await require(viewer, "expenses")
    if body.receipt_key:
        await _call(expense_receipt.check, body.receipt_key)
    values = body.model_dump(exclude={"note"})
    return BooksSaved(id=await _call(store.save_expense, viewer.agency_id, viewer.user_id, None, description=body.note, **values))


@router.put("/expenses/{expense_id}", response_model=BooksSaved)
async def update_expense(viewer: Viewer, body: BooksExpenseInput, expense_id: RowId):
    await require(viewer, "expenses")
    if body.receipt_key:
        await _call(expense_receipt.check, body.receipt_key)
    values = body.model_dump(exclude={"note"})
    return BooksSaved(id=await _call(store.save_expense, viewer.agency_id, viewer.user_id, expense_id, description=body.note, **values))


@router.post("/receipt-upload", response_model=BooksReceiptUpload, responses={503: {}})
async def receipt_upload(viewer: Viewer, body: BooksReceiptUploadRequest):
    await require(viewer, "expenses")
    signed = await _call(expense_receipt.sign_upload, body.content_type)
    await _call(store.record_upload, viewer.agency_id, viewer.user_id, signed.asset_key)
    return BooksReceiptUpload(url=signed.url, fields=signed.fields, asset_key=signed.asset_key, max_bytes=signed.max_bytes)


@router.get("/expenses/{expense_id}/receipt", response_model=BooksLink)
async def receipt_link(viewer: Viewer, expense_id: RowId):
    await require(viewer, "expenses")
    key = await _call(store.receipt_key, viewer.agency_id, expense_id)
    return BooksLink(url=await _call(expense_receipt.signed_link, key))


# ---------- export ----------

@router.get("/export/{report}.{file_type}", response_class=Response,
            responses={200: {"content": {media: {} for media in MEDIA.values()}}})
async def export(viewer: Viewer, report: Report, file_type: Literal["xlsx", "pdf"], date_from: date | None = None,
                 date_to: date | None = None, account_id: Annotated[str | None, Query(max_length=36)] = None):
    await require(viewer, {"ticket-sales": "ticket_sales", "expenses": "expenses", "ledger": "accounts",
                           "customer-dues": "customer_dues"}[report])
    title, table = await _call(service.table_for, viewer.agency_id, report, date_from, date_to, account_id)
    data = await _call(service.excel, title, table) if file_type == "xlsx" \
        else await _call(service.pdf, viewer.agency_id, title, table, date_from, date_to)
    return Response(data, media_type=MEDIA[file_type],
                    headers={"Content-Disposition": f'attachment; filename="{report}.{file_type}"', "Cache-Control": "private, no-store"})


# ---------- Super Admin: one agency's books, read only ----------

admin_router = APIRouter(prefix="/admin/agencies/{agency_id}/books", tags=["agency books"],
                         responses={403: {"description": "Super Admin only."}, 404: {}})


def _agency_exists(agency_id: str) -> None:
    with agencies.application_engine().begin() as connection:
        if not connection.execute(text("SELECT 1 FROM agencies WHERE id = :a"), {"a": agency_id}).first():
            raise HTTPException(404, "Agency not found.")


async def require_agency_books(user: Annotated[BackOfficeUser, Depends(require_super_admin)],
                               agency_id: Annotated[str, Path(max_length=128)]) -> str:
    await run_in_threadpool(_agency_exists, agency_id)
    return agency_id


AgencyId = Annotated[str, Depends(require_agency_books)]


@admin_router.get("/accounts", response_model=BooksAccountList)
async def admin_accounts(agency: AgencyId):
    return BooksAccountList(items=await _call(service.account_list, agency))


@admin_router.get("/ledger", response_model=BooksLedger)
async def admin_ledger(agency: AgencyId, account_id: Annotated[str | None, Query(max_length=36)] = None,
                       date_from: date | None = None, date_to: date | None = None):
    return BooksLedger(**await _call(service.ledger, agency, account_id, date_from, date_to))


@admin_router.get("/sales", response_model=BooksSaleList)
async def admin_sales(agency: AgencyId, date_from: date | None = None, date_to: date | None = None):
    return _sale_list(await _call(store.sales, agency, date_from=date_from, date_to=date_to))


@admin_router.get("/expenses", response_model=BooksExpenseList)
async def admin_expenses(agency: AgencyId, date_from: date | None = None, date_to: date | None = None):
    return _expense_list(await _call(store.expenses, agency, date_from=date_from, date_to=date_to))


@admin_router.get("/dues", response_model=BooksDueList)
async def admin_dues(agency: AgencyId):
    return _due_list(await _call(store.dues, agency))
