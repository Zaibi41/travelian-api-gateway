"""Finance operations (migration 0037): Overview, Supplier Balances and Ledger, Ticket Sale Entry, Supplier Refunds,
Customer Dues, business/personal accounts, and the booking detail's supplier settlement, payment difference and sold-through.

Who may do what (the gateway decides; the page only hides what it is told it can't do):
- Finance screens: the Finance permission (require_finance). Supplier figures also need the cost and margin permission.
- Ticket Sale Entry (D55): Finance saves an entry confirmed; any other back-office user submits it for Finance to confirm.
  Editing (correcting) and deleting a saved entry: Super Admin only (require_super_admin).
- Accounts: FINANCE_ACCOUNT_ROLES (as Accounts & Ledgers).
- Booking supplier billable amount and settlement: cost and margin, plus Finance or record payments. Payment difference and
  sold-through: Finance or record payments.
Nothing here moves money or calls a supplier.
"""

from __future__ import annotations

from datetime import date, datetime, time, timedelta, timezone
from typing import Annotated, Literal
from urllib.parse import quote

from fastapi import APIRouter, Depends, HTTPException, Query
from fastapi import Path as PathParam
from pydantic import BaseModel, Field
from starlette.concurrency import run_in_threadpool

from app.core.field_visibility import (FINANCE, FULL_ACCESS_ROLES, RECORD_PAYMENTS, BackOfficeUser, require_back_office, require_finance,
                                       require_finance_accounts, require_super_admin)
from app.db import agency_deposits as deposit_store, agency_wallets as wallets, expenses as expense_store, finance as store, finance_ops as ops, payment_accounts, servicing, supplier_ledger as ledger
from app.schemas.booking_common import BookingMoney
from app.schemas.finance import ChargePayerView
from app.services import expense_receipt, ticket_pdf
from app.services.payment_proof import ProofError

PKT_OFFSET = timedelta(hours=5)
router = APIRouter(prefix="/admin/finance", tags=["admin finance"], responses={
    403: {"description": "Not allowed for this role."}, 503: {"description": "Database not available."}})
booking_router = APIRouter(prefix="/admin/bookings", tags=["admin bookings"], responses={403: {}, 503: {}})

SUPPLIER_ID = "^[a-z0-9][a-z0-9_-]{1,39}$"
REFERENCE = "^[A-Za-z0-9-]{4,32}$"


def money(amount: int | None) -> BookingMoney | None:
    return None if amount is None else BookingMoney(amount_minor=amount, currency="PKR")


def actor(viewer: BackOfficeUser) -> store.Actor:
    return store.Actor(viewer.user_id, viewer.role)


def refused(error: store.FinanceRefused) -> HTTPException:
    return HTTPException(error.status, error.message, headers={"X-Error-Code": error.code})


async def _call(fn, *args, **kwargs):
    try:
        return await run_in_threadpool(lambda: fn(*args, **kwargs))
    except store.FinanceRefused as error:
        raise refused(error) from None


SECTION_LABEL = {"api": "API", "direct": "Direct airline ID", "b2b": "B2B portal", "group": "Group supplier", "hotels": "Hotels"}


def _is_finance(viewer: BackOfficeUser) -> bool:
    return viewer.can(FINANCE)


async def require_supplier_viewer(viewer: Annotated[BackOfficeUser, Depends(require_finance)]) -> BackOfficeUser:
    if not viewer.visibility.cost_and_margin:
        raise HTTPException(403, "Supplier balances need the cost and margin permission.")
    return viewer


def _range(date_from: date | None, date_to: date | None) -> tuple[datetime | None, datetime | None]:
    """Pakistan days to UTC instants: [from 00:00 PKT, to+1 00:00 PKT)."""
    start = datetime.combine(date_from, time.min) - PKT_OFFSET if date_from else None
    end = datetime.combine(date_to + timedelta(days=1), time.min) - PKT_OFFSET if date_to else None
    from datetime import timezone

    return (start.replace(tzinfo=timezone.utc) if start else None, end.replace(tzinfo=timezone.utc) if end else None)


# ============================================================================================ Supplier Balances
class SupplierView(BaseModel):
    id: str
    name: str
    section: Literal["api", "direct", "b2b", "group", "hotels"]
    booking_mode: Literal["api", "manual"]
    balance_mode: Literal["api", "manual"]
    settlement_tag: Literal["DTS", "IATA"] | None = Field(None, description="Reference only (D53).")
    opening_balance: BookingMoney | None = None
    opening_set_at: datetime | None = None
    total_topped_up: BookingMoney
    total_deducted: BookingMoney
    current_balance: BookingMoney | None = Field(None, description="None: not set up yet (manual) or not read yet (API).")
    status: Literal["ok", "low", "negative", "not_set_up"]
    low_threshold: BookingMoney | None = None
    last_updated: datetime | None = None
    tracking_since: datetime | None = None


class SupplierList(BaseModel):
    suppliers: list[SupplierView]


def _supplier_view(b: ledger.Balance) -> SupplierView:
    s = b.supplier
    return SupplierView(id=s.id, name=s.name, section=s.section, booking_mode=s.booking_mode, balance_mode=s.balance_mode,  # type: ignore[arg-type]
                        settlement_tag=s.settlement_tag, opening_balance=money(s.opening_balance_minor) if s.opening_set_at else None,  # type: ignore[arg-type]
                        opening_set_at=s.opening_set_at, total_topped_up=money(b.topped_up_minor), total_deducted=money(b.deducted_minor),  # type: ignore[arg-type]
                        current_balance=money(b.current_minor), status=b.status, low_threshold=money(s.low_threshold_minor),  # type: ignore[arg-type]
                        last_updated=b.last_updated, tracking_since=b.tracking_since)


@router.get("/suppliers", response_model=SupplierList)
async def list_suppliers(viewer: Annotated[BackOfficeUser, Depends(require_supplier_viewer)]) -> SupplierList:
    """Every supplier: API-integrated first, then direct airline IDs. Balance, totals, status and threshold."""
    return SupplierList(suppliers=[_supplier_view(b) for b in await run_in_threadpool(ledger.balances)])


class AddSupplierRequest(BaseModel):
    name: str = Field(min_length=2, max_length=120)
    section: Literal["direct", "b2b", "group", "hotels"] = Field("direct", description="api is for suppliers connected in code only.")
    settlement_tag: Literal["DTS", "IATA"] | None = None
    low_threshold_minor: int | None = Field(None, ge=0, le=100_000_000_000)


@router.post("/suppliers", response_model=SupplierView, status_code=201, responses={409: {}, 422: {}})
async def add_supplier(viewer: Annotated[BackOfficeUser, Depends(require_supplier_viewer)], body: AddSupplierRequest) -> SupplierView:
    """Onboard a supplier (manual booking and balance). Its balance starts once an opening balance or top-up is recorded."""
    s = await _call(ledger.add_supplier, actor(viewer), name=body.name, section=body.section, settlement_tag=body.settlement_tag,
                    low_threshold_minor=body.low_threshold_minor)
    return await _one(s.id)


async def _one(supplier_id: str) -> SupplierView:
    found = next((b for b in await run_in_threadpool(lambda: ledger.balances(include_inactive=True)) if b.supplier.id == supplier_id), None)
    if found is None:
        raise HTTPException(404, "Supplier not found.")
    return _supplier_view(found)


class UpdateSupplierRequest(BaseModel):
    name: str | None = Field(None, min_length=2, max_length=120)
    section: Literal["direct", "b2b", "group", "hotels"] | None = None
    low_threshold_minor: int | None = Field(None, ge=0, le=100_000_000_000)
    settlement_tag: Literal["DTS", "IATA"] | None = None
    fields: list[Literal["name", "section", "low_threshold_minor", "settlement_tag"]] = Field(
        description="Which fields to change (null clears the threshold or tag). Name and type can't be changed on a supplier connected by API.")


@router.patch("/suppliers/{supplier_id}", response_model=SupplierView, responses={404: {}})
async def update_supplier(viewer: Annotated[BackOfficeUser, Depends(require_supplier_viewer)], body: UpdateSupplierRequest,
                          supplier_id: str = PathParam(pattern=SUPPLIER_ID)) -> SupplierView:
    """Name, type, the low-balance threshold and the DTS / IATA reference tag. The balance itself is never edited here."""
    if any(getattr(body, f) is None for f in ("name", "section") if f in body.fields):
        raise HTTPException(422, "Enter the supplier's name and type.")
    await _call(ledger.update_supplier, actor(viewer), supplier_id, {f: getattr(body, f) for f in body.fields})
    from app.services import supplier_wallets

    if supplier_id in ("southair", "sooperfare"):
        await supplier_wallets.check_low(supplier_id)
    return await _one(supplier_id)


class DeletedSupplier(BaseModel):
    deleted: bool = Field(True, description="Off Supplier Balances and Purchased from. Its history keeps its name; adding the same name"
                                            " again brings it back with that history.")


@router.delete("/suppliers/{supplier_id}", response_model=DeletedSupplier, responses={404: {}, 409: {"description": "api_supplier."}})
async def delete_supplier(viewer: Annotated[BackOfficeUser, Depends(require_supplier_viewer)],
                          supplier_id: str = PathParam(pattern=SUPPLIER_ID)) -> DeletedSupplier:
    """Take a supplier off the list. Suppliers connected by API can't be deleted."""
    await _call(ledger.delete_supplier, actor(viewer), supplier_id)
    return DeletedSupplier()


class OpeningRequest(BaseModel):
    amount_minor: int = Field(ge=-100_000_000_000, le=100_000_000_000)
    as_of: datetime


@router.post("/suppliers/{supplier_id}/opening", response_model=SupplierView, responses={404: {}, 409: {}, 422: {}})
async def set_opening(viewer: Annotated[BackOfficeUser, Depends(require_supplier_viewer)], body: OpeningRequest,
                      supplier_id: str = PathParam(pattern=SUPPLIER_ID)) -> SupplierView:
    """Once per manual supplier: the balance it held on `as_of` (from the portal or the Excel sheet). Later: adjustments."""
    await _call(ledger.set_opening, actor(viewer), supplier_id, body.amount_minor, body.as_of)
    return await _one(supplier_id)


class TopUpRequest(BaseModel):
    kind: Literal["top_up", "adjustment"] = "top_up"
    amount_minor: int = Field(ge=-100_000_000_000, le=100_000_000_000)
    reference: str | None = Field(None, max_length=120)
    reason: str | None = Field(None, max_length=500)
    occurred_at: datetime
    paid_from_account_id: str | None = Field(None, max_length=36)


@router.post("/suppliers/{supplier_id}/top-ups", response_model=SupplierView, status_code=201, responses={404: {}, 409: {}, 422: {}})
async def add_top_up(viewer: Annotated[BackOfficeUser, Depends(require_supplier_viewer)], body: TopUpRequest,
                     supplier_id: str = PathParam(pattern=SUPPLIER_ID)) -> SupplierView:
    """A top-up (adds) or an adjustment (+/-, with a reason; refused if it would take the balance below zero, D52)."""
    await _call(ledger.add_top_up, actor(viewer), supplier_id, kind=body.kind, amount_minor=body.amount_minor, reference=body.reference,
                reason=body.reason, occurred_at=body.occurred_at, paid_from_account_id=body.paid_from_account_id)
    from app.services import supplier_wallets

    if supplier_id == "sooperfare":
        await supplier_wallets.check_low(supplier_id)
    return await _one(supplier_id)


class LedgerItemView(BaseModel):
    at: datetime
    kind: Literal["opening", "top_up", "adjustment", "refund_credit", "booking_charge", "ticket_sale", "ticket_sale_reversal", "balance_check"]
    amount: BookingMoney | None = Field(None, description="+ adds, - deducts. None for a balance read.")
    balance_after: BookingMoney | None = Field(None, description="Running balance (manual suppliers), or the balance read (API).")
    description: str
    reference: str | None = None
    booking_reference: str | None = None
    ticket_sale_number: int | None = None
    by_role: str | None = None
    counted: bool = Field(True, description="False: before the balance started (shown for history, not in the balance).")


class LedgerView(BaseModel):
    supplier: SupplierView
    items: list[LedgerItemView] = Field(description="Oldest first.")


@router.get("/suppliers/{supplier_id}/ledger", response_model=LedgerView, responses={404: {}})
async def supplier_ledger(viewer: Annotated[BackOfficeUser, Depends(require_supplier_viewer)],
                          supplier_id: str = PathParam(pattern=SUPPLIER_ID)) -> LedgerView:
    """Every balance-affecting event in order: opening, top-ups, adjustments, refund credits applied, and each deduction with
    what caused it (a Ticket Sale Entry, a booking issued automatically or by staff, or a Supplier payment settlement)."""
    s, b, items = await _call(ledger.ledger, supplier_id)
    return LedgerView(supplier=_supplier_view(b), items=[LedgerItemView(
        at=i.at, kind=i.kind, amount=money(i.amount_minor), balance_after=money(i.balance_minor), description=i.description,  # type: ignore[arg-type]
        reference=i.reference, booking_reference=i.booking_reference, ticket_sale_number=i.ticket_sale_number, by_role=i.by_role,
        counted=i.counted) for i in items])


# ============================================================================================ Ticket Sale Entry
class PassengerRequest(BaseModel):
    name: str = Field(min_length=1, max_length=160)
    ticket_number: str | None = Field(None, max_length=30)
    cost_minor: int = Field(ge=0, le=100_000_000_000)
    sale_minor: int = Field(ge=0, le=100_000_000_000)
    document_type: Literal["PSPT", "NATI"] | None = Field(None, description="Passport (PSPT) or CNIC (NATI), as in the person form.")
    document_number: str | None = Field(None, max_length=40, description=(
        "Only Super Admin and Admin ever read it back in full; others get the last 4 characters. A masked value (with *) is never saved."))
    document_expiry: date | None = None
    person_id: str | None = Field(None, max_length=36, description="The saved person this passenger is.")


class SaleRequest(BaseModel):
    channel: Literal["direct", "b2b", "other"]
    agency_id: str | None = Field(None, max_length=36)
    customer_person_id: str | None = Field(None, max_length=36)
    passenger_name: str | None = Field(None, max_length=160)
    travel_date: date | None = None
    trip_type: Literal["one_way", "return"] | None = Field(None, description=(
        "travelian#565. one_way clears the return fields. return needs return_date, or for a group ticket the return flight and departure."))
    return_date: date | None = None
    return_flight_number: str | None = Field(None, max_length=12)
    return_departure_at: datetime | None = None
    route: str | None = Field(None, max_length=80)
    pnr: str | None = Field(None, max_length=20)
    supplier_id: str | None = Field(None, max_length=40)
    cost_minor: int = Field(0, ge=0, le=100_000_000_000, description="Ignored when passengers are sent per passenger: the gateway "
                                                                    "totals them. With amounts=total: the PNR's total cost.")
    sale_minor: int = Field(0, ge=0, le=100_000_000_000, description="Ignored when passengers are sent per passenger: the gateway "
                                                                    "totals them. With amounts=total: the PNR's total sale price.")
    amounts: Literal["per_passenger", "total"] = Field("per_passenger", description=(
        "Issue 314. per_passenger: each passenger's cost and sale price. total (Total for PNR): cost_minor and sale_minor are the "
        "PNR's totals; the gateway splits each equally across the passengers in whole rupees, the rest to Passenger 1, and the "
        "passengers' own amounts are ignored."))
    received_minor: int = Field(0, ge=0, le=100_000_000_000)
    payment_account_id: str | None = Field(None, max_length=36, description="Customer paid into.")
    ticket_status: Literal["issued", "on_hold", "awaiting_final_pnr"] = "issued"
    notes: str | None = Field(None, max_length=1000)
    supplier_payment: Literal["balance", "bank_transfer", "unpaid"] | None = Field(
        None, description="How the supplier was paid: balance (the airline ID's balance or the supplier wallet), bank_transfer, unpaid.")
    supplier_paid_account_id: str | None = Field(None, max_length=36, description="bank_transfer: the account the supplier was paid from.")
    supplier_paid_reference: str | None = Field(None, max_length=120, description="bank_transfer: the transaction reference.")
    airline: str | None = Field(None, max_length=80)
    flight_number: str | None = Field(None, max_length=12)
    departure_at: datetime | None = Field(None, description="Group tickets. Without a time zone: Pakistan time.")
    passengers: list[PassengerRequest] = Field(default_factory=list, max_length=ops.MAX_PASSENGERS)
    booked_at: datetime | None = Field(None, description="Booked on (required). Without a time zone: Pakistan time. Not in the future.")
    issued_at: datetime | None = Field(None, description="Issued on: required when ticket_status is issued (ignored otherwise); not earlier "
                                                         "than booked_at, not in the future. Without a time zone: Pakistan time.")
    ticketing_deadline: datetime | None = Field(None, description="Required when ticket_status is on_hold (ignored otherwise). Staff are "
                                                                  "alerted 2 hours before it. Without a time zone: Pakistan time.")
    supplier_booking_ref: str | None = Field(None, max_length=40, description="The supplier's own booking reference, e.g. SPA-ZCP.")
    cash_note: str | None = Field(None, max_length=200, description="Paid in cash: a short note, for example who gave it. Ignored otherwise.")
    sale_date: date | None = Field(None, description=(
        "The day the sale counts on (Pakistan time): in All sales, reports, Customer Dues and the activity feed. Default: the day "
        "Issued on / Booked on falls on, else today. Past days are allowed, future days refused. When sent, a Booked on (and an "
        "Issued on, for an issued ticket) that isn't sent comes from it. A correction that omits it keeps the stored one."))
    old_sale: bool | None = Field(None, description=(
        "Old sale: record only, no balance changes (supplier, airline ID, wallet, payables, accounts). Super Admin and Admin only; "
        "refused (403) for other roles. Default false; a correction that omits it keeps the stored value."))

    def to_input(self) -> ops.SaleInput:
        values = self.model_dump(exclude={"passengers", "amounts"})
        for key in ("departure_at", "return_departure_at", "booked_at", "issued_at", "ticketing_deadline"):
            if values[key] is not None and values[key].tzinfo is None:
                values[key] = values[key].replace(tzinfo=ops.PKT)
        if self.amounts == "total" and self.passengers:
            costs, sales = ops.split_total(self.cost_minor, len(self.passengers)), ops.split_total(self.sale_minor, len(self.passengers))
            passengers = tuple(ops.Passenger(p.name, p.ticket_number, costs[i], sales[i], p.document_type, p.document_number, p.document_expiry,
                                             p.person_id) for i, p in enumerate(self.passengers))
        else:
            passengers = tuple(ops.Passenger(p.name, p.ticket_number, p.cost_minor, p.sale_minor, p.document_type, p.document_number,
                                             p.document_expiry, p.person_id) for p in self.passengers)
        return ops.SaleInput(**values, passengers=passengers)


class SalePreviewView(BaseModel):
    cost: BookingMoney | None = Field(None, description="Total cost (the passengers' costs added up).")
    sale: BookingMoney | None = Field(None, description="Total sale price (the passengers' sale prices added up).")
    profit: BookingMoney
    due: BookingMoney
    effects: list[str] = Field(description="What saving will do, in order (the 'This entry will also' box).")
    problems: list[str] = Field(description="Why it can't be saved yet; empty when it can.")
    confirmed_on_save: bool = Field(description="True for Finance (saved confirmed); False: submitted for Finance to confirm.")


@router.post("/ticket-sales/preview", response_model=SalePreviewView)
async def preview_sale(viewer: Annotated[BackOfficeUser, Depends(require_back_office)], body: SaleRequest) -> SalePreviewView:
    """Worked out by the gateway as the form is filled: profit, what's due, and what saving will do. Saves nothing."""
    sale = body.to_input()
    await _call(ops.check_old_sale_role, viewer.role, sale)
    p = await _call(ops.preview_sale, sale, confirmed=_is_finance(viewer))
    return SalePreviewView(cost=money(sale.cost_minor), sale=money(sale.sale_minor), profit=money(p.profit_minor), due=money(p.due_minor), effects=p.effects, problems=p.problems,  # type: ignore[arg-type]
                           confirmed_on_save=_is_finance(viewer))


class PassengerView(BaseModel):
    position: int
    name: str
    ticket_number: str | None = None
    document_type: Literal["PSPT", "NATI"] | None = None
    document_number: str | None = Field(None, description="Full for Super Admin and Admin; others get only the last 4 characters.")
    document_expiry: date | None = None
    person_id: str | None = None
    cost: BookingMoney
    sale: BookingMoney


class SaleView(BaseModel):
    id: str
    number: int
    channel: Literal["direct", "b2b", "other"]
    agency_name: str | None = None
    passenger_name: str
    travel_date: date | None = None
    trip_type: Literal["one_way", "return"] = "one_way"
    return_date: date | None = None
    return_flight_number: str | None = None
    return_departure_at: datetime | None = None
    route: str | None = None
    pnr: str | None = None
    agency_id: str | None = None
    customer_person_id: str | None = None
    supplier_id: str | None = None
    supplier_name: str | None = None
    cost: BookingMoney
    sale: BookingMoney
    received: BookingMoney
    due: BookingMoney
    profit: BookingMoney
    payment_account_id: str | None = None
    payment_account: str | None = None
    ticket_status: Literal["issued", "on_hold", "awaiting_final_pnr"]
    state: Literal["confirmed", "pending", "rejected", "reversed", "deleted"]
    supplier_type: Literal["own_airline_id", "b2b_partner", "group_supplier"] | None = Field(None, description="Purchased from: the source type.")
    supplier_payment: Literal["balance", "bank_transfer", "unpaid"] | None = None
    supplier_paid_account_id: str | None = None
    supplier_paid_account: str | None = None
    supplier_paid_reference: str | None = None
    supplier_paid_at: datetime | None = None
    airline: str | None = None
    flight_number: str | None = None
    departure_at: datetime | None = None
    final_pnr: str | None = None
    has_ticket_pdf: bool = False
    passengers: list[PassengerView] = Field(default_factory=list)
    amounts: Literal["per_passenger", "total"] = Field("per_passenger", description=(
        "total: the passengers' amounts are a Total for PNR split (issue 314), so the form shows the two totals again."))
    notes: str | None = None
    submitted_by_role: str | None = None
    submitted_at: datetime
    confirmed_at: datetime | None = None
    rejected_reason: str | None = None
    corrects_number: int | None = Field(None, description="This entry is the correction of that entry number.")
    corrected_by_number: int | None = Field(None, description="Reversed: the entry number that replaced it.")
    reversed_at: datetime | None = Field(None, description="When it was reversed or deleted.")
    correction_reason: str | None = Field(None, description="Why it was reversed or deleted.")
    booked_at: datetime | None = Field(None, description="Booked on. submitted_at is the system's own Entry created time.")
    issued_at: datetime | None = Field(None, description="Issued on (Issued tickets).")
    ticketing_deadline: datetime | None = Field(None, description="On-hold tickets: the ticketing deadline.")
    supplier_booking_ref: str | None = None
    cash_note: str | None = None
    sale_date: date | None = Field(None, description="The day the sale counts on (Pakistan time).")
    old_sale: bool = Field(False, description="Recorded only: it changes no balance.")


def document_number_for(viewer: BackOfficeUser | None, number: str | None) -> str | None:
    """The full number for Super Admin and Admin; everyone else (and no viewer) gets only the last 4 characters."""
    return number if viewer is not None and viewer.role in ops.FULL_DOCUMENT_ROLES else ops.mask_document(number)


def _sale_view(s: ops.Sale, viewer: BackOfficeUser | None = None) -> SaleView:
    return SaleView(id=s.id, number=s.number, channel=s.channel, agency_name=s.agency_name, passenger_name=s.passenger_name,  # type: ignore[arg-type]
                    agency_id=s.agency_id, customer_person_id=s.customer_person_id, payment_account_id=s.payment_account_id,
                    travel_date=s.travel_date, route=s.route, pnr=s.pnr, supplier_id=s.supplier_id, supplier_name=s.supplier_name,
                    cost=money(s.cost_minor), sale=money(s.sale_minor), received=money(s.received_minor), due=money(s.due_minor),  # type: ignore[arg-type]
                    profit=money(s.profit_minor), payment_account=s.payment_account, ticket_status=s.ticket_status, state=s.state,  # type: ignore[arg-type]
                    notes=s.notes, submitted_by_role=s.submitted_by_role, submitted_at=s.submitted_at, confirmed_at=s.confirmed_at,
                    rejected_reason=s.rejected_reason, corrects_number=s.corrects_number, corrected_by_number=s.corrected_by_number,
                    reversed_at=s.reversed_at, correction_reason=s.correction_reason, supplier_type=s.supplier_type,  # type: ignore[arg-type]
                    supplier_payment=s.supplier_payment, supplier_paid_account_id=s.supplier_paid_account_id,  # type: ignore[arg-type]
                    supplier_paid_account=s.supplier_paid_account, supplier_paid_reference=s.supplier_paid_reference, supplier_paid_at=s.supplier_paid_at,
                    airline=s.airline, flight_number=s.flight_number, departure_at=s.departure_at, final_pnr=s.final_pnr,
                    has_ticket_pdf=s.has_ticket_pdf, booked_at=s.booked_at, issued_at=s.issued_at, ticketing_deadline=s.ticketing_deadline,
                    trip_type=s.trip_type, return_date=s.return_date, return_flight_number=s.return_flight_number,  # type: ignore[arg-type]
                    return_departure_at=s.return_departure_at,
                    supplier_booking_ref=s.supplier_booking_ref, cash_note=s.cash_note, sale_date=s.sale_date, old_sale=s.old_sale,
                    amounts="total" if ops.is_split_total(s.passengers) else "per_passenger",
                    passengers=[PassengerView(position=i, name=p.name, ticket_number=p.ticket_number, cost=money(p.cost_minor),  # type: ignore[arg-type]
                                              sale=money(p.sale_minor), document_type=p.document_type,  # type: ignore[arg-type]
                                              document_number=document_number_for(viewer, p.document_number), document_expiry=p.document_expiry,
                                              person_id=p.person_id) for i, p in enumerate(s.passengers, start=1)])  # type: ignore[arg-type]


@router.post("/ticket-sales", response_model=SaleView, status_code=201, responses={409: {"description": "negative_balance (D52)."}, 422: {}})
async def create_sale(viewer: Annotated[BackOfficeUser, Depends(require_back_office)], body: SaleRequest) -> SaleView:
    """D55: Finance saves it confirmed (and the supplier deduction, if any, is checked against D52 first); anyone else submits it
    for Finance to confirm."""
    return _sale_view(await _call(ops.create_sale, actor(viewer), body.to_input(), finance_role=_is_finance(viewer)), viewer)


class SaleList(BaseModel):
    items: list[SaleView]
    can_confirm: bool
    can_edit: bool = Field(False, description="Super Admin: may edit (correct) and delete entries.")


@router.get("/ticket-sales", response_model=SaleList)
async def list_sales(viewer: Annotated[BackOfficeUser, Depends(require_back_office)],
                     state: Literal["confirmed", "pending", "rejected", "reversed", "voided"] | None = None,
                     supplier: Annotated[str | None, Query(max_length=40, pattern="^[a-z0-9][a-z0-9_-]{1,39}$",
                                                           description="Purchased from: a supplier id, or none (Travelian — Direct, no platform).")] = None,
                     issued_from: Annotated[date | None, Query(description="Issued on or after this day (Pakistan time).")] = None,
                     issued_to: Annotated[date | None, Query(description="Issued on or before this day (Pakistan time).")] = None,
                     ) -> SaleList:
    """Finance sees every entry; other staff see only the ones they submitted. Voided entries are listed only with
    state=voided (stored as "deleted"). issued_from / issued_to: only entries issued in those days (travelian#317)."""
    stored = "deleted" if state == "voided" else state
    start, end = _range(issued_from, issued_to)
    items = await run_in_threadpool(lambda: ops.list_sales(state=stored, supplier=supplier, issued_from=start, issued_to=end, limit=200))
    if not _is_finance(viewer):
        items = [s for s in items if s.submitted_by_user_id == viewer.user_id]
    return SaleList(items=[_sale_view(s, viewer) for s in items], can_confirm=_is_finance(viewer), can_edit=viewer.role in FULL_ACCESS_ROLES)


HISTORY_LABELS = {
    "ticket_sale_recorded": "Saved and confirmed", "ticket_sale_submitted": "Submitted", "ticket_sale_confirmed": "Confirmed",
    "ticket_sale_rejected": "Rejected", "ticket_sale_final_pnr_recorded": "Final PNR recorded", "ticket_sale_supplier_paid": "Supplier paid",
    "ticket_sale_corrected": "Edited", "ticket_sale_reversed": "Reversed", "ticket_sale_correction_recorded": "Saved as a correction",
    "ticket_sale_voided": "Voided", "ticket_sale_deleted": "Voided", "ticket_sale_charge_recorded": "Airline charge recorded",
    "ticket_sale_charge_supplier_paid": "Airline charge paid to supplier",
    "ticket_sale_fee_payment_recorded": "Fee payment received",
}


class SaleEvent(BaseModel):
    at: datetime
    number: int = Field(description="The entry the event is on (a correction has its own number).")
    label: str
    by_name: str | None = None
    by_role: str | None = None
    reason: str | None = None


class SaleDetailPassenger(BaseModel):
    name: str
    ticket_number: str | None = None
    document_type: Literal["PSPT", "NATI"] | None = None
    document_number: str | None = Field(None, description="Full for Super Admin and Admin; others get only the last 4 characters.")
    document_expiry: date | None = None
    person_id: str | None = None
    sale: BookingMoney
    cost: BookingMoney | None = Field(None, description="Only with the cost and margin permission.")


class SaleChargeView(BaseModel):
    id: str
    charge_type: Literal["reissue", "void", "penalty"]
    amount: BookingMoney
    charged_to: Literal["agency", "customer"] | None = Field(None, description="Omitted: Travelian bears it.")
    charged_to_name: str | None = None
    reason: str
    supplier_reference: str | None = None
    recorded_at: datetime


class SaleServicing(BaseModel):
    """travelian#495: the entry's reissue, void and penalty charges and who pays a new one."""

    charges: list[SaleChargeView]
    charge_payer: ChargePayerView
    can_record: bool = Field(description="A confirmed, ticketed entry.")
    can_correct: bool = Field(False, description="Voided, with fees: only a minus amount can be recorded.")
    paid_by_bank: bool = Field(False, description="A new charge is transferred to the supplier's bank, not taken from a balance.")
    owed_to_supplier: BookingMoney | None = Field(None, description="Charges still to be transferred to the supplier.")


class AddSaleChargeRequest(BaseModel):
    charge_type: Literal["reissue", "void", "penalty"]
    amount_minor: int = Field(ge=-100_000_000_000, le=100_000_000_000, description="Negative to correct an earlier charge.")
    reason: str = Field(min_length=1, max_length=500)
    supplier_reference: str | None = Field(None, max_length=120)
    paid_account_id: str | None = Field(None, max_length=36, description=(
        "paid_by_bank only: the account it was already transferred from. Omit: it is owed until marked paid."))
    paid_reference: str | None = Field(None, max_length=120, description="With paid_account_id: the transaction reference.")


class SaleDetail(BaseModel):
    """One entry, read only (frontend issue 472). Purchased from needs the supplier names permission; cost and profit need
    cost and margin; neither is sent otherwise."""
    id: str
    number: int
    state: Literal["confirmed", "pending", "rejected", "reversed", "deleted"]
    ticket_status: Literal["issued", "on_hold", "awaiting_final_pnr"]
    channel: Literal["direct", "b2b", "other"]
    agency_name: str | None = None
    customer_name: str
    passengers: list[SaleDetailPassenger]
    pnr: str | None = None
    final_pnr: str | None = None
    route: str | None = None
    travel_date: date | None = None
    departure_at: datetime | None = None
    trip_type: Literal["one_way", "return"] = "one_way"
    return_date: date | None = None
    return_flight_number: str | None = None
    return_departure_at: datetime | None = None
    airline: str | None = None
    flight_number: str | None = None
    supplier_booking_ref: str | None = None
    booked_at: datetime | None = None
    issued_at: datetime | None = None
    ticketing_deadline: datetime | None = None
    submitted_at: datetime
    purchased_from: str | None = None
    supplier_type: Literal["own_airline_id", "b2b_partner", "group_supplier"] | None = None
    cost: BookingMoney | None = None
    sale: BookingMoney
    received: BookingMoney
    due: BookingMoney
    profit: BookingMoney | None = None
    payment_account: str | None = None
    cash_note: str | None = None
    sale_date: date | None = None
    old_sale: bool = False
    notes: str | None = None
    rejected_reason: str | None = None
    correction_reason: str | None = None
    corrects_number: int | None = None
    corrected_by_number: int | None = None
    history: list[SaleEvent]
    editable: SaleView | None = Field(None, description="Super Admin, on a confirmed or pending entry: what the edit form starts from.")
    can_void: bool = False
    servicing_charged: BookingMoney | None = Field(None, description="travelian#495: charges the customer owes, included in due.")
    servicing: SaleServicing | None = Field(None, description="Finance with the cost and margin permission only.")
    fee_received: BookingMoney | None = Field(None, description="Voided entry: paid by the customer against its fees.")
    can_record_fee_payment: bool = Field(False, description="Finance, voided entry whose customer still owes a fee.")


@router.get("/ticket-sales/entry/{number}", response_model=SaleDetail, response_model_exclude_none=True, responses={404: {}})
async def sale_detail(viewer: Annotated[BackOfficeUser, Depends(require_back_office)], number: int = PathParam(ge=1, le=2_000_000_000)) -> SaleDetail:
    """As the list: Finance reads any entry; other staff only the ones they submitted. Agency and customer roles are refused."""
    found = await run_in_threadpool(ops.sale_with_history, number)
    if found is None or (not _is_finance(viewer) and found[0].submitted_by_user_id != viewer.user_id):
        raise HTTPException(404, "Ticket sale not found.")
    s, events = found
    names, margin = viewer.visibility.supplier_names, viewer.visibility.cost_and_margin
    full = viewer.role in FULL_ACCESS_ROLES
    if not _sees_charges(viewer):  # travelian#495: their reasons are about supplier charges
        events = [e for e in events if not e["action"].startswith("ticket_sale_charge_")]
    return SaleDetail(
        id=s.id, number=s.number, state=s.state, ticket_status=s.ticket_status, channel=s.channel, agency_name=s.agency_name,  # type: ignore[arg-type]
        customer_name=s.passenger_name, pnr=s.pnr, final_pnr=s.final_pnr, route=s.route, travel_date=s.travel_date,
        departure_at=s.departure_at, airline=s.airline, flight_number=s.flight_number, supplier_booking_ref=s.supplier_booking_ref,
        trip_type=s.trip_type, return_date=s.return_date, return_flight_number=s.return_flight_number,  # type: ignore[arg-type]
        return_departure_at=s.return_departure_at,
        booked_at=s.booked_at, issued_at=s.issued_at, ticketing_deadline=s.ticketing_deadline, submitted_at=s.submitted_at,
        passengers=[SaleDetailPassenger(name=p.name, ticket_number=p.ticket_number, sale=money(p.sale_minor),  # type: ignore[arg-type]
                                        cost=money(p.cost_minor) if margin else None, document_type=p.document_type,  # type: ignore[arg-type]
                                        document_number=document_number_for(viewer, p.document_number), document_expiry=p.document_expiry,
                                        person_id=p.person_id) for p in s.passengers],
        purchased_from=(s.supplier_name or "Travelian — Direct (no platform)") if names else None,
        supplier_type=s.supplier_type if names else None,  # type: ignore[arg-type]
        cost=money(s.cost_minor) if margin else None, sale=money(s.sale_minor), received=money(s.received_minor),  # type: ignore[arg-type]
        due=money(s.due_minor), profit=money(s.profit_minor) if margin else None, payment_account=s.payment_account,  # type: ignore[arg-type]
        cash_note=s.cash_note, notes=s.notes, rejected_reason=s.rejected_reason, correction_reason=s.correction_reason,
        sale_date=s.sale_date, old_sale=s.old_sale, corrects_number=s.corrects_number, corrected_by_number=s.corrected_by_number,
        history=[SaleEvent(at=e["at"], number=e["number"], label=HISTORY_LABELS.get(e["action"]) or e["action"].replace("_", " ").capitalize(),
                           by_name=e["actor_name"], by_role=e["actor_role"], reason=e["reason"]) for e in events
                 if names or e["action"] not in ("ticket_sale_supplier_paid", "ticket_sale_charge_supplier_paid")],
        editable=_sale_view(s, viewer) if full and s.state in ("confirmed", "pending") else None,
        can_void=full and s.state in ("confirmed", "pending", "rejected"),
        servicing_charged=money(s.customer_charges_minor) if s.customer_charges_minor else None,
        servicing=await _sale_servicing(viewer, s.id),
        fee_received=money(s.fee_received_minor) if s.fee_received_minor else None,
        can_record_fee_payment=_is_finance(viewer) and s.state == "deleted" and s.due_minor > 0 and s.customer_charges_minor > 0,
    )


def _sees_charges(viewer: BackOfficeUser) -> bool:
    return _is_finance(viewer) and viewer.visibility.cost_and_margin


async def _sale_servicing(viewer: BackOfficeUser, sale_id: str) -> SaleServicing | None:
    if not _sees_charges(viewer):
        return None
    info = await _call(servicing.entry_servicing, sale_id, supplier_names=viewer.visibility.supplier_names)
    if info is None:  # before migration 0074
        return None
    return SaleServicing(
        charges=[SaleChargeView(id=c.id, charge_type=c.charge_type, amount=money(c.amount_minor),  # type: ignore[arg-type]
                                charged_to=c.payer if c.passed_on_minor else None, charged_to_name=c.agency_name if c.passed_on_minor else None,
                                reason=c.reason, supplier_reference=c.supplier_reference, recorded_at=c.recorded_at) for c in info.charges],
        charge_payer=ChargePayerView(payer=info.payer.kind, name=info.payer.name, note=info.note, correction_note=info.correction_note),
        can_record=info.can_record, can_correct=info.can_correct, paid_by_bank=info.bank_supplier_name is not None,
        owed_to_supplier=money(info.owed_minor) if info.owed_minor else None)


@router.post("/ticket-sales/{sale_id}/charges", response_model=SaleServicing, status_code=201,
             responses={404: {}, 409: {"description": "insufficient_wallet, below_zero, negative_balance or not_chargeable."}, 422: {}})
async def add_sale_charge(viewer: Annotated[BackOfficeUser, Depends(require_finance)], body: AddSaleChargeRequest,
                          sale_id: str = PathParam(max_length=36)) -> SaleServicing:
    """travelian#495: an airline's reissue, void or penalty charge on a Ticket Sale Entry. Whoever the ticket was issued for
    pays (decided here, not by the caller). Needs the cost and margin permission too. Audited."""
    if not viewer.visibility.cost_and_margin:
        raise HTTPException(403, "Recording supplier charges needs the cost and margin permission.")
    await _call(servicing.add_entry_charge, sale_id, actor(viewer), charge_type=body.charge_type, amount_minor=body.amount_minor,
                reason=body.reason, supplier_reference=body.supplier_reference, paid_account_id=body.paid_account_id,
                paid_reference=body.paid_reference)
    return await _sale_servicing(viewer, sale_id)  # type: ignore[return-value]


class FeePaymentRequest(BaseModel):
    amount_minor: int = Field(gt=0, le=100_000_000_000)
    account_id: str = Field(min_length=1, max_length=36, description="The account the money was received into.")
    reference: str | None = Field(None, max_length=120)


@router.post("/ticket-sales/{sale_id}/fee-payments", status_code=204, responses={404: {}, 409: {}, 422: {}, 503: {}})
async def record_fee_payment(viewer: Annotated[BackOfficeUser, Depends(require_finance)], body: FeePaymentRequest,
                             sale_id: str = PathParam(max_length=36)) -> None:
    """travelian#495: the customer's payment of the fees on a voided entry. The entry is not changed. Audited."""
    await _call(servicing.record_fee_payment, actor(viewer), sale_id, amount_minor=body.amount_minor, account_id=body.account_id,
                reference=body.reference)


class RejectRequest(BaseModel):
    reason: str = Field(min_length=1, max_length=500)


@router.post("/ticket-sales/{sale_id}/confirm", response_model=SaleView, responses={404: {}, 409: {}})
async def confirm_sale(viewer: Annotated[BackOfficeUser, Depends(require_finance)], sale_id: str = PathParam(max_length=36)) -> SaleView:
    return _sale_view(await _call(ops.confirm_sale, actor(viewer), sale_id), viewer)


@router.post("/ticket-sales/{sale_id}/reject", response_model=SaleView, responses={404: {}, 409: {}, 422: {}})
async def reject_sale(viewer: Annotated[BackOfficeUser, Depends(require_finance)], body: RejectRequest,
                      sale_id: str = PathParam(max_length=36)) -> SaleView:
    return _sale_view(await _call(ops.reject_sale, actor(viewer), sale_id, body.reason), viewer)


class CorrectionRequest(SaleRequest):
    reason: str = Field(min_length=1, max_length=500, description="Why the entry is being corrected (kept in the audit log).")

    def to_input(self) -> ops.SaleInput:
        return SaleRequest(**self.model_dump(exclude={"reason"})).to_input()


@router.post("/ticket-sales/{sale_id}/correct/preview", response_model=SalePreviewView, responses={404: {}, 409: {}})
async def preview_correction(viewer: Annotated[BackOfficeUser, Depends(require_super_admin)], body: SaleRequest,
                             sale_id: str = PathParam(max_length=36)) -> SalePreviewView:
    """What saving the edit will do, worked out against the real balances and rolled back. Saves nothing."""
    sale = body.to_input()
    p = await _call(ops.preview_correction, sale_id, sale, actor(viewer))
    return SalePreviewView(cost=money(sale.cost_minor), sale=money(sale.sale_minor), profit=money(p.profit_minor), due=money(p.due_minor), effects=p.effects, problems=p.problems,  # type: ignore[arg-type]
                           confirmed_on_save=True)


@router.post("/ticket-sales/{sale_id}/correct", response_model=SaleView, responses={404: {}, 409: {}, 422: {}})
async def correct_sale(viewer: Annotated[BackOfficeUser, Depends(require_super_admin)], body: CorrectionRequest,
                       sale_id: str = PathParam(max_length=36)) -> SaleView:
    """Super Admin. Details only, or a pending entry: changed in place. A confirmed entry's money (cost, sale, received, airline
    ID, payment account, status): the original is reversed and the corrected entry returned (a new number). Logged with the reason."""
    return _sale_view(await _call(ops.correct_sale, actor(viewer), sale_id, body.to_input(), body.reason), viewer)


class DeleteRequest(BaseModel):
    reason: str = Field(min_length=1, max_length=500)


@router.post("/ticket-sales/{sale_id}/void", response_model=SaleView, responses={404: {}, 409: {}, 422: {}})
async def void_sale(viewer: Annotated[BackOfficeUser, Depends(require_super_admin)], body: DeleteRequest,
                    sale_id: str = PathParam(max_length=36)) -> SaleView:
    """Super Admin. Voids the entry (a reason is required): it leaves every balance but is never deleted; it is listed
    under state=voided and the audit log keeps it as it was (ticket_sale_voided)."""
    return _sale_view(await _call(ops.delete_sale, actor(viewer), sale_id, body.reason, "ticket_sale_voided"), viewer)


@router.post("/ticket-sales/{sale_id}/delete", response_model=SaleView, responses={404: {}, 409: {}, 422: {}}, deprecated=True)
async def delete_sale(viewer: Annotated[BackOfficeUser, Depends(require_super_admin)], body: DeleteRequest,
                      sale_id: str = PathParam(max_length=36)) -> SaleView:
    """Kept for older pages: the same as /void."""
    return _sale_view(await _call(ops.delete_sale, actor(viewer), sale_id, body.reason, "ticket_sale_voided"), viewer)


class Option(BaseModel):
    id: str
    name: str
    detail: str | None = None
    source_type: Literal["own_airline_id", "b2b_partner", "group_supplier"] | None = Field(
        None, description="Suppliers: the Purchased from source type. Hotel suppliers are not listed.")


class SaleOptions(BaseModel):
    suppliers: list[Option]
    accounts: list[Option]
    cash_account: Option | None = Field(None, description="Travelian's cash: a choice for Customer paid into only.")
    partners: list[Option] = Field(description="B2B partner agencies.")
    is_finance: bool


@router.get("/ticket-sales/options", response_model=SaleOptions)
async def sale_options(viewer: Annotated[BackOfficeUser, Depends(require_back_office)]) -> SaleOptions:
    from sqlalchemy import text

    def read():
        with ops.agencies.application_engine().begin() as connection:
            suppliers = [Option(id=s.id, name=s.name, detail=SECTION_LABEL.get(s.section, s.section), source_type=ops.SOURCE_TYPES[s.section])  # type: ignore[arg-type]
                         for s in ledger.suppliers(connection) if s.section in ops.SOURCE_TYPES]
            accounts = [Option(id=r[0], name=r[1], detail=r[2]) for r in connection.execute(text(
                "SELECT id, label, ownership FROM payment_accounts WHERE active AND method <> 'cash' ORDER BY ownership, label")).all()]
            partners = [Option(id=r[0], name=r[1]) for r in connection.execute(text("SELECT id, name FROM agencies ORDER BY name LIMIT 500")).all()]
            cash_id, cash_label = payment_accounts.cash_account(connection, viewer.user_id)
        return SaleOptions(suppliers=suppliers, accounts=accounts, cash_account=Option(id=cash_id, name=cash_label), partners=partners,
                           is_finance=_is_finance(viewer))
    return await run_in_threadpool(read)


def _own(viewer: BackOfficeUser) -> str | None:
    """Without Finance, staff act only on the entries they submitted (they see only those)."""
    return None if _is_finance(viewer) else viewer.user_id


class FinalPnrTicket(BaseModel):
    position: int = Field(ge=1, le=99)
    ticket_number: str | None = Field(None, max_length=30)


class FinalPnrRequest(BaseModel):
    final_pnr: str = Field(min_length=5, max_length=20)
    tickets: list[FinalPnrTicket] = Field(default_factory=list, max_length=ops.MAX_PASSENGERS)
    ticket_pdf_key: str | None = Field(None, max_length=300, description="From /ticket-pdf/upload, once the PDF is uploaded.")
    issued_at: datetime | None = Field(None, description="When the ticket was issued (travelian#317): required when the entry is awaiting "
                                                         "its final PNR (it becomes Issued). Without a time zone: Pakistan time.")


@router.post("/ticket-sales/{sale_id}/final-pnr", response_model=SaleView, responses={404: {}, 409: {}, 422: {}})
async def record_final_pnr(viewer: Annotated[BackOfficeUser, Depends(require_back_office)], body: FinalPnrRequest,
                           sale_id: str = PathParam(max_length=36)) -> SaleView:
    """A group ticket's final PNR, ticket numbers and ticket PDF. An entry awaiting its final PNR becomes Issued (no money moves).
    Finance: any entry; other staff: their own."""
    if body.ticket_pdf_key:
        try:
            await run_in_threadpool(ticket_pdf.check, body.ticket_pdf_key)
        except ProofError as error:
            raise HTTPException(error.status, error.message, headers={"X-Error-Code": error.code}) from None
    return _sale_view(await _call(ops.record_final_pnr, actor(viewer), sale_id, final_pnr=body.final_pnr,
                                  tickets={t.position: t.ticket_number for t in body.tickets}, ticket_pdf_key=body.ticket_pdf_key, own_user_id=_own(viewer),
                                  issued_at=body.issued_at.replace(tzinfo=ops.PKT) if body.issued_at and body.issued_at.tzinfo is None else body.issued_at), viewer)


class TicketPdfUpload(BaseModel):
    url: str
    fields: dict[str, str]
    ticket_pdf_key: str
    max_bytes: int


@router.post("/ticket-sales/ticket-pdf/upload", response_model=TicketPdfUpload, responses={503: {}})
async def ticket_pdf_upload(viewer: Annotated[BackOfficeUser, Depends(require_back_office)]) -> TicketPdfUpload:
    """A one-time signed POST (10 minutes) for the browser to upload a ticket PDF (at most 10 MB) to private storage. Only this
    user can then attach it, to one entry, within a day."""
    try:
        signed = await run_in_threadpool(ticket_pdf.sign_upload)
    except ProofError as error:
        raise HTTPException(error.status, error.message, headers={"X-Error-Code": error.code}) from None
    await run_in_threadpool(ops.record_upload, signed.asset_key, viewer.user_id)
    return TicketPdfUpload(url=signed.url, fields=signed.fields, ticket_pdf_key=signed.asset_key, max_bytes=signed.max_bytes)


class LinkView(BaseModel):
    url: str


@router.get("/ticket-sales/{sale_id}/ticket-pdf", response_model=LinkView, responses={404: {}})
async def ticket_pdf_link(viewer: Annotated[BackOfficeUser, Depends(require_back_office)], sale_id: str = PathParam(max_length=36)) -> LinkView:
    """A link to the ticket PDF, valid for 5 minutes."""
    key = await _call(ops.ticket_pdf_key, sale_id, _own(viewer))
    try:
        return LinkView(url=await run_in_threadpool(ticket_pdf.signed_link, key))
    except ProofError as error:
        raise HTTPException(error.status, error.message, headers={"X-Error-Code": error.code}) from None


class WhatsAppView(BaseModel):
    url: str = Field(description="Opens WhatsApp with the customer's number (when saved) and the message; staff press send.")
    text: str


@router.get("/ticket-sales/{sale_id}/whatsapp", response_model=WhatsAppView, responses={404: {}, 409: {}})
async def ticket_whatsapp(viewer: Annotated[BackOfficeUser, Depends(require_back_office)], sale_id: str = PathParam(max_length=36)) -> WhatsAppView:
    """Send to passenger on WhatsApp: the final PNR, flight and ticket numbers, ready to send from staff's WhatsApp. Nothing is
    sent from here."""
    message = await _call(ops.whatsapp_message, sale_id, _own(viewer))
    phone = "".join(c for c in (message.phone or "") if c.isdigit())
    return WhatsAppView(url=f"https://wa.me/{phone}?text={quote(message.text)}" if phone else f"https://wa.me/?text={quote(message.text)}",
                        text=message.text)


class SupplierPaidRequest(BaseModel):
    account_id: str = Field(min_length=1, max_length=36)
    reference: str = Field(min_length=1, max_length=120)


@router.post("/ticket-sales/{sale_id}/supplier-paid", response_model=SaleView, responses={404: {}, 409: {}, 422: {}})
async def mark_supplier_paid(viewer: Annotated[BackOfficeUser, Depends(require_supplier_viewer)], body: SupplierPaidRequest,
                             sale_id: str = PathParam(max_length=36)) -> SaleView:
    """Finance: a "Not paid yet" supplier cost paid by bank transfer. It leaves Unpaid to supplier and comes out of the account."""
    return _sale_view(await _call(ops.mark_supplier_paid, actor(viewer), sale_id, account_id=body.account_id, reference=body.reference), viewer)


class ChargesPaidRequest(SupplierPaidRequest):
    supplier_id: str = Field(min_length=1, max_length=40)


@router.post("/ticket-sales/{sale_id}/charges/supplier-paid", status_code=204, responses={404: {}, 409: {}, 422: {}})
async def mark_charges_paid(viewer: Annotated[BackOfficeUser, Depends(require_supplier_viewer)], body: ChargesPaidRequest,
                            sale_id: str = PathParam(max_length=36)) -> None:
    """travelian#495: the airline charges owed to this supplier for the entry were transferred. Comes out of the account."""
    await _call(servicing.mark_charges_paid, actor(viewer), sale_id, supplier_id=body.supplier_id, account_id=body.account_id,
                reference=body.reference)


class PayableView(BaseModel):
    sale_id: str
    number: int
    supplier_id: str
    supplier_name: str
    passenger_name: str
    pnr: str | None = None
    route: str | None = None
    amount: BookingMoney
    since: datetime
    charges: bool = Field(False, description="Airline charges not yet transferred (mark them paid with .../charges/supplier-paid).")


class PayableList(BaseModel):
    items: list[PayableView] = Field(description="Oldest first.")
    total: BookingMoney


@router.get("/supplier-payables", response_model=PayableList)
async def supplier_payables(viewer: Annotated[BackOfficeUser, Depends(require_supplier_viewer)]) -> PayableList:
    """Unpaid to supplier: confirmed Ticket Sale Entries saved as "Not paid yet", and airline charges still to be transferred,
    until Finance marks them paid."""
    items = await run_in_threadpool(ops.supplier_payables)
    return PayableList(items=[PayableView(sale_id=p.sale_id, number=p.number, supplier_id=p.supplier_id, supplier_name=p.supplier_name,
                                          passenger_name=p.passenger_name, pnr=p.pnr, route=p.route, amount=money(p.amount_minor),  # type: ignore[arg-type]
                                          since=p.since, charges=p.charges) for p in items],
                       total=money(sum(p.amount_minor for p in items)))  # type: ignore[arg-type]


# ============================================================================================ Supplier Refunds
class SupplierRefundView(BaseModel):
    id: str
    number: int
    supplier_id: str
    supplier_name: str
    booking_reference: str | None = None
    reference: str | None = None
    amount: BookingMoney
    applied: BookingMoney
    remaining: BookingMoney
    reason: str
    status: Literal["requested", "chased", "received", "written_off"]
    opened_on: date
    days_outstanding: int
    status_note: str | None = None
    next_statuses: list[str]
    can_apply_credit: bool


def _refund_view(r: ops.SupplierRefund) -> SupplierRefundView:
    return SupplierRefundView(id=r.id, number=r.number, supplier_id=r.supplier_id, supplier_name=r.supplier_name, booking_reference=r.booking_reference,
                      reference=r.reference, amount=money(r.amount_minor), applied=money(r.applied_minor), remaining=money(r.remaining_minor),  # type: ignore[arg-type]
                      reason=r.reason, status=r.status, opened_on=r.opened_on, days_outstanding=r.days_outstanding(ops.today_pkt()),  # type: ignore[arg-type]
                      status_note=r.status_note, next_statuses=list(ops.REFUND_FLOW.get(r.status, ())),
                      can_apply_credit=r.status in ops.REFUND_OPEN and r.remaining_minor > 0)


class SupplierRefundList(BaseModel):
    items: list[SupplierRefundView]
    pending_count: int
    pending_total: BookingMoney


@router.get("/supplier-refunds", response_model=SupplierRefundList)
async def list_refunds(viewer: Annotated[BackOfficeUser, Depends(require_supplier_viewer)],
                       status: Literal["requested", "chased", "received", "written_off"] | None = None,
                       supplier_id: str | None = Query(None, pattern=SUPPLIER_ID)) -> SupplierRefundList:
    items = await run_in_threadpool(lambda: ops.list_refunds(status=status, supplier_id=supplier_id))
    pending = await run_in_threadpool(lambda: [r for r in ops.list_refunds() if r.status in ops.REFUND_OPEN])
    return SupplierRefundList(items=[_refund_view(r) for r in items], pending_count=len(pending),
                      pending_total=money(sum(r.remaining_minor for r in pending)))  # type: ignore[arg-type]


class OpenRefundRequest(BaseModel):
    supplier_id: str = Field(pattern=SUPPLIER_ID)
    booking_reference: str | None = Field(None, max_length=32)
    reference: str | None = Field(None, max_length=64)
    amount_minor: int = Field(gt=0, le=100_000_000_000)
    reason: str = Field(min_length=1, max_length=1000)
    opened_on: date | None = None


@router.post("/supplier-refunds", response_model=SupplierRefundView, status_code=201, responses={422: {}})
async def open_refund(viewer: Annotated[BackOfficeUser, Depends(require_supplier_viewer)], body: OpenRefundRequest) -> SupplierRefundView:
    return _refund_view(await _call(ops.open_refund, actor(viewer), **body.model_dump()))


class RefundStatusRequest(BaseModel):
    status: Literal["chased", "received", "written_off"]
    note: str | None = Field(None, max_length=500)


@router.post("/supplier-refunds/{refund_id}/status", response_model=SupplierRefundView, responses={404: {}, 409: {}, 422: {}})
async def move_refund(viewer: Annotated[BackOfficeUser, Depends(require_supplier_viewer)], body: RefundStatusRequest,
                      refund_id: str = PathParam(max_length=36)) -> SupplierRefundView:
    return _refund_view(await _call(ops.move_refund, actor(viewer), refund_id, body.status, body.note))


class ApplyCreditRequest(BaseModel):
    booking_reference: str = Field(pattern=REFERENCE)
    billable_minor: int | None = Field(None, gt=0, le=100_000_000_000, description="Set the booking's supplier billable amount first (if not set).")


@router.post("/supplier-refunds/{refund_id}/apply", response_model=SupplierRefundView, responses={404: {}, 409: {}, 422: {}})
async def apply_credit(viewer: Annotated[BackOfficeUser, Depends(require_supplier_viewer)], body: ApplyCreditRequest,
                       refund_id: str = PathParam(max_length=36)) -> SupplierRefundView:
    """D56: settle a booking's supplier charge with this refund credit instead of fresh cash (the balance pays any rest; D52)."""
    refund = next((r for r in await run_in_threadpool(ops.list_refunds) if r.id == refund_id), None)
    if refund is None:
        raise HTTPException(404, "Supplier refund not found.")
    if body.billable_minor is not None:
        await _call(ops.set_billable, actor(viewer), body.booking_reference, billable_minor=body.billable_minor, supplier_id=refund.supplier_id, note=None)
    await _call(ops.settle, actor(viewer), body.booking_reference, method="refund_credit", refund_id=refund_id)
    updated = next(r for r in await run_in_threadpool(ops.list_refunds) if r.id == refund_id)
    return _refund_view(updated)


# ================================================================================================ Customer Dues
class DueView(BaseModel):
    kind: Literal["booking", "ticket_sale"]
    reference: str
    customer: str | None = None
    total: BookingMoney
    received: BookingMoney
    due: BookingMoney
    days_outstanding: int
    payment_account: str | None = Field(None, description="Where the part payment went (partly paid only).")


class DueList(BaseModel):
    items: list[DueView]
    total_due: BookingMoney


@router.get("/customer-dues", response_model=DueList)
async def customer_dues(viewer: Annotated[BackOfficeUser, Depends(require_finance)]) -> DueList:
    dues = await run_in_threadpool(ops.customer_dues)
    today = ops.today_pkt()
    return DueList(items=[DueView(kind=d.kind, reference=d.reference, customer=d.customer, total=money(d.total_minor), received=money(d.received_minor),  # type: ignore[arg-type]
                                  due=money(d.due_minor), days_outstanding=max((today - (d.since + PKT_OFFSET).date()).days, 0),  # type: ignore[arg-type]
                                  payment_account=d.payment_account) for d in dues],
                   total_due=money(sum(d.due_minor for d in dues)))  # type: ignore[arg-type]


# ================================================================================================ Pending tickets (travelian#496)
class PendingTicketView(BaseModel):
    kind: Literal["booking", "ticket_sale"]
    reference: str
    customer: str | None = None
    pnr: str | None = None
    route: str | None = None
    on_hold: bool
    no_supplier_charge: bool | None = Field(None, description="Omitted without the cost and margin permission.")
    unpaid: bool
    total: BookingMoney
    due: BookingMoney
    since: datetime
    hold_until: datetime | None = Field(None, description="When the hold or ticketing deadline ends (on hold only).")


class PendingTicketList(BaseModel):
    items: list[PendingTicketView]
    total_due: BookingMoney


@router.get("/pending-tickets", response_model=PendingTicketList)
async def pending_tickets(viewer: Annotated[BackOfficeUser, Depends(require_finance)]) -> PendingTicketList:
    """Flight and group tickets on hold, with no supplier charge, or unpaid; oldest first. Without the cost and margin
    permission the supplier-charge check is not sent, and a ticket listed only for it is left out."""
    cost = viewer.visibility.cost_and_margin
    rows = await run_in_threadpool(ops.pending_tickets, datetime.now(timezone.utc))
    if not cost:
        rows = [r for r in rows if r.on_hold or r.due_minor]
    return PendingTicketList(
        items=[PendingTicketView(kind=r.kind, reference=r.reference, customer=r.customer, pnr=r.pnr, route=r.route, on_hold=r.on_hold,  # type: ignore[arg-type]
                                 no_supplier_charge=r.no_supplier_charge if cost else None, unpaid=r.due_minor > 0,
                                 total=money(r.total_minor), due=money(r.due_minor), since=r.since, hold_until=r.hold_until)  # type: ignore[arg-type]
               for r in rows],
        total_due=money(sum(r.due_minor for r in rows)))  # type: ignore[arg-type]


# ================================================================================================ Expenses (#251)
ExpenseCategory = Literal["salaries", "rent", "utilities", "software", "marketing", "legal", "other"]


class ExpenseRequest(BaseModel):
    spent_on: date
    category: ExpenseCategory
    amount_minor: int = Field(gt=0, le=expense_store.MAX_AMOUNT_MINOR)
    payment_account_id: str = Field(max_length=36, description="The account it was paid from (Accounts & Ledgers).")
    note: str | None = Field(None, max_length=500)
    receipt_key: str | None = Field(None, max_length=300, description="From /expenses/receipt/upload, once the file is uploaded.")


class ExpenseCorrection(ExpenseRequest):
    reason: str = Field(min_length=1, max_length=500, description="Why it is being changed (kept in the audit log).")


class ExpenseView(BaseModel):
    id: str
    number: int
    spent_on: date
    category: ExpenseCategory
    amount: BookingMoney
    payment_account_id: str
    payment_account: str | None = None
    payment_account_ownership: Literal["business", "personal"] | None = None
    note: str | None = None
    has_receipt: bool = False
    recorded_by: str | None = Field(None, description="Name of the user who recorded it.")
    recorded_by_role: str | None = None
    recorded_at: datetime
    state: Literal["active", "voided"]
    void_reason: str | None = None
    voided_at: datetime | None = None


class ExpenseList(BaseModel):
    items: list[ExpenseView]
    total: BookingMoney = Field(description="Sum of the listed expenses.")
    can_edit: bool = Field(description="Edit and Void: Super Admin only (the gateway refuses anyone else).")


def _expense_view(e: expense_store.Expense) -> ExpenseView:
    return ExpenseView(id=e.id, number=e.number, spent_on=e.spent_on, category=e.category, amount=money(e.amount_minor),  # type: ignore[arg-type]
                       payment_account_id=e.payment_account_id, payment_account=e.payment_account,
                       payment_account_ownership=e.payment_account_ownership, note=e.note, has_receipt=e.has_receipt,  # type: ignore[arg-type]
                       recorded_by=e.recorded_by_name, recorded_by_role=e.recorded_by_role, recorded_at=e.recorded_at, state=e.state,  # type: ignore[arg-type]
                       void_reason=e.void_reason, voided_at=e.voided_at)


def _expense_input(body: ExpenseRequest) -> expense_store.ExpenseInput:
    return expense_store.ExpenseInput(body.spent_on, body.category, body.amount_minor, body.payment_account_id, body.note, body.receipt_key)


async def _check_receipt(key: str | None) -> None:
    if key:
        try:
            await run_in_threadpool(expense_receipt.check, key)
        except ProofError as error:
            raise HTTPException(error.status, error.message, headers={"X-Error-Code": error.code}) from None


def _require_full_access(viewer: BackOfficeUser) -> None:
    if viewer.role not in FULL_ACCESS_ROLES:
        raise HTTPException(403, "Only a Super Admin can edit or void an expense.")


@router.get("/expenses", response_model=ExpenseList)
async def list_expenses(viewer: Annotated[BackOfficeUser, Depends(require_finance)],
                        state: Literal["active", "voided"] = "active") -> ExpenseList:
    """Expenses, newest first. Voided ones are listed only with state=voided."""
    items = await run_in_threadpool(lambda: expense_store.list_expenses(state=state))
    return ExpenseList(items=[_expense_view(e) for e in items], total=money(sum(e.amount_minor for e in items)),  # type: ignore[arg-type]
                       can_edit=viewer.role in FULL_ACCESS_ROLES)


@router.post("/expenses", response_model=ExpenseView, status_code=201, responses={422: {}})
async def record_expense(viewer: Annotated[BackOfficeUser, Depends(require_finance)], body: ExpenseRequest) -> ExpenseView:
    """Record an expense; the account's balance goes down by it."""
    await _check_receipt(body.receipt_key)
    return _expense_view(await _call(expense_store.create, actor(viewer), _expense_input(body)))


@router.put("/expenses/{expense_id}", response_model=ExpenseView, responses={404: {}, 409: {}, 422: {}})
async def correct_expense(viewer: Annotated[BackOfficeUser, Depends(require_finance)], body: ExpenseCorrection,
                          expense_id: str = PathParam(max_length=36)) -> ExpenseView:
    """Super Admin: change an expense in place, with a reason. A new receipt replaces the old one; none keeps it."""
    _require_full_access(viewer)
    await _check_receipt(body.receipt_key)
    return _expense_view(await _call(expense_store.update, actor(viewer), expense_id, _expense_input(body), reason=body.reason))


@router.post("/expenses/{expense_id}/void", response_model=ExpenseView, responses={404: {}, 409: {}, 422: {}})
async def void_expense(viewer: Annotated[BackOfficeUser, Depends(require_finance)], body: RejectRequest,
                       expense_id: str = PathParam(max_length=36)) -> ExpenseView:
    """Super Admin: void an expense with a reason. It no longer counts in the account's balance."""
    _require_full_access(viewer)
    return _expense_view(await _call(expense_store.void, actor(viewer), expense_id, body.reason))


class ReceiptUploadRequest(BaseModel):
    content_type: Literal["application/pdf", "image/jpeg", "image/png", "image/webp"]


class ReceiptUpload(BaseModel):
    url: str
    fields: dict[str, str]
    receipt_key: str
    max_bytes: int


@router.post("/expenses/receipt/upload", response_model=ReceiptUpload, responses={422: {}, 503: {}})
async def expense_receipt_upload(viewer: Annotated[BackOfficeUser, Depends(require_finance)], body: ReceiptUploadRequest) -> ReceiptUpload:
    """A one-time signed POST (10 minutes) to upload a receipt (PDF or image, at most 10 MB) to private storage. Only this user
    can then attach it, to one expense, within a day."""
    try:
        signed = await run_in_threadpool(expense_receipt.sign_upload, body.content_type)
    except ProofError as error:
        raise HTTPException(error.status, error.message, headers={"X-Error-Code": error.code}) from None
    await run_in_threadpool(expense_store.record_upload, signed.asset_key, viewer.user_id)
    return ReceiptUpload(url=signed.url, fields=signed.fields, receipt_key=signed.asset_key, max_bytes=signed.max_bytes)


@router.get("/expenses/{expense_id}/receipt", response_model=LinkView, responses={404: {}})
async def expense_receipt_link(viewer: Annotated[BackOfficeUser, Depends(require_finance)], expense_id: str = PathParam(max_length=36)) -> LinkView:
    """A link to the receipt, valid for 5 minutes."""
    key = await _call(expense_store.receipt_key, expense_id)
    try:
        return LinkView(url=await run_in_threadpool(expense_receipt.signed_link, key))
    except ProofError as error:
        raise HTTPException(error.status, error.message, headers={"X-Error-Code": error.code}) from None


# ================================================================================================ Accounts
class AccountView(BaseModel):
    id: str
    label: str
    method: str
    bank_name: str | None = None
    account_title: str | None = None
    account_number: str | None = None
    iban: str | None = None
    ownership: Literal["business", "personal"]
    active: bool
    opening_balance: BookingMoney
    sales_received: BookingMoney = Field(description="Booking payments recorded into it + Ticket Sale Entry amounts received into it.")
    top_ups_paid: BookingMoney = Field(description="Supplier top-ups paid from it.")
    supplier_payments: BookingMoney | None = Field(None, description="Ticket Sale Entry supplier costs and airline charges paid from it by bank transfer.")
    expenses: BookingMoney | None = Field(None, description="Finance > Expenses paid from it (not voided).")
    agency_deposits: BookingMoney | None = Field(None, description="Approved agency deposits paid into it.")
    current_balance: BookingMoney


class CashReceiptView(BaseModel):
    number: int
    at: datetime
    customer: str
    amount: BookingMoney
    note: str | None = None


class AccountList(BaseModel):
    business: list[AccountView]
    personal: list[AccountView]
    business_total: BookingMoney
    personal_total: BookingMoney
    cash: list[AccountView] = Field(default_factory=list, description="Travelian's cash, apart from the bank accounts.")
    cash_total: BookingMoney | None = None
    cash_receipts: list[CashReceiptView] = Field(default_factory=list, description="Received in cash on Ticket Sale Entries, newest first.")


def _account_view(a: ops.AccountBalance) -> AccountView:
    return AccountView(id=a.id, label=a.label, method=a.method, bank_name=a.bank_name, account_title=a.account_title, account_number=a.account_number,
                       iban=a.iban, ownership=a.ownership, active=a.active, opening_balance=money(a.opening_minor),  # type: ignore[arg-type]
                       sales_received=money(a.sales_received_minor), top_ups_paid=money(a.top_ups_paid_minor),  # type: ignore[arg-type]
                       supplier_payments=money(a.supplier_payments_minor), expenses=money(a.expenses_minor),  # type: ignore[arg-type]
                       agency_deposits=money(a.agency_deposits_minor),  # type: ignore[arg-type]
                       current_balance=money(a.current_minor))  # type: ignore[arg-type]


@router.get("/accounts", response_model=AccountList)
async def accounts(viewer: Annotated[BackOfficeUser, Depends(require_finance_accounts)]) -> AccountList:
    """Business and personal bank accounts (D54: personal accounts are never in the company totals), and cash apart from them."""
    rows = await run_in_threadpool(ops.account_balances)
    cash, banks = [a for a in rows if a.method == "cash"], [a for a in rows if a.method != "cash"]
    receipts = await run_in_threadpool(ops.cash_receipts) if cash else []
    business, personal = [a for a in banks if a.ownership == "business"], [a for a in banks if a.ownership == "personal"]
    return AccountList(business=[_account_view(a) for a in business], personal=[_account_view(a) for a in personal],
                       business_total=money(sum(a.current_minor for a in business if a.active)),  # type: ignore[arg-type]
                       personal_total=money(sum(a.current_minor for a in personal if a.active)),  # type: ignore[arg-type]
                       cash=[_account_view(a) for a in cash],
                       cash_total=money(sum(a.current_minor for a in cash)) if cash else None,  # type: ignore[arg-type]
                       cash_receipts=[CashReceiptView(number=r.number, at=r.at, customer=r.customer, amount=money(r.amount_minor),  # type: ignore[arg-type]
                                                      note=r.note) for r in receipts])


class AccountUpdate(BaseModel):
    ownership: Literal["business", "personal"] | None = None
    opening_balance_minor: int | None = Field(None, ge=-100_000_000_000, le=100_000_000_000)


@router.patch("/accounts/{account_id}", response_model=AccountList, responses={404: {}, 422: {}})
async def update_account(viewer: Annotated[BackOfficeUser, Depends(require_finance_accounts)], body: AccountUpdate,
                         account_id: str = PathParam(max_length=36)) -> AccountList:
    await _call(ops.update_account, actor(viewer), account_id, ownership=body.ownership, opening_balance_minor=body.opening_balance_minor)
    return await accounts(viewer)


# ================================================================================================ Overview
class SupplierAttention(BaseModel):
    supplier_id: str
    supplier_name: str
    status: Literal["low", "negative"]
    current_balance: BookingMoney
    low_threshold: BookingMoney | None = None


class ActivityView(BaseModel):
    at: datetime
    kind: Literal["top_up", "ticket_sale"]
    title: str
    amount: BookingMoney
    by_role: str | None = None
    link: str | None = None


class OverviewView(BaseModel):
    total_supplier_balance: BookingMoney | None = Field(None, description="Suppliers whose balance is known. Cost and margin only.")
    suppliers_attention_count: int = Field(0, description="Negative or below threshold.")
    suppliers_negative_count: int = 0
    total_bank_balance: BookingMoney
    include_personal: bool
    total_customer_dues: BookingMoney
    customer_dues_count: int
    total_profit: BookingMoney | None = Field(None, description="Booking profit (as Reports) + Ticket Sale Entry profit, in the range. Cost and margin only.")
    profit_not_known: int = 0
    pending_refunds_count: int
    pending_refunds_total: BookingMoney
    pending_sales_count: int
    attention: list[SupplierAttention]
    activity: list[ActivityView]
    suppliers: list[Option]


@router.get("/overview", response_model=OverviewView)
async def overview(viewer: Annotated[BackOfficeUser, Depends(require_finance)], date_from: date | None = None, date_to: date | None = None,
                   account_type: Literal["business", "all"] = "business", supplier_id: str | None = Query(None, pattern=SUPPLIER_ID)) -> OverviewView:
    """Finance overview tiles. Supplier and profit figures need the cost and margin permission."""
    start, end = _range(date_from, date_to)
    cost = viewer.visibility.cost_and_margin

    def build() -> OverviewView:
        balances = [b for b in ledger.balances() if not supplier_id or b.supplier.id == supplier_id]
        known = [b for b in balances if b.current_minor is not None]
        attention = [b for b in known if b.status in ("low", "negative")]
        accounts = [a for a in ops.account_balances()
                    if a.active and a.method != "cash" and (account_type == "all" or a.ownership == "business")]
        dues = ops.customer_dues()
        refunds = [r for r in ops.list_refunds(supplier_id=supplier_id) if r.status in ops.REFUND_OPEN]
        view = OverviewView(
            suppliers_attention_count=len(attention) if cost else 0, suppliers_negative_count=sum(1 for b in attention if b.status == "negative") if cost else 0,
            total_bank_balance=money(sum(a.current_minor for a in accounts)), include_personal=account_type == "all",  # type: ignore[arg-type]
            total_customer_dues=money(sum(d.due_minor for d in dues)), customer_dues_count=len(dues),  # type: ignore[arg-type]
            pending_refunds_count=len(refunds), pending_refunds_total=money(sum(r.remaining_minor for r in refunds)),  # type: ignore[arg-type]
            pending_sales_count=ops.pending_sales_count(),
            attention=[SupplierAttention(supplier_id=b.supplier.id, supplier_name=b.supplier.name, status=b.status, current_balance=money(b.current_minor),  # type: ignore[arg-type]
                                     low_threshold=money(b.supplier.low_threshold_minor)) for b in attention] if cost else [],
            activity=[ActivityView(at=a.at, kind=a.kind, title=a.title, amount=money(a.amount_minor), by_role=a.by_role, link=a.link)  # type: ignore[arg-type]
                      for a in ops.activity(start=start, end=end, supplier_id=supplier_id)] if cost else [],
            suppliers=[Option(id=b.supplier.id, name=b.supplier.name) for b in ledger.balances()] if cost else [],
        )
        if cost:
            view.total_supplier_balance = money(sum(b.current_minor for b in known))  # type: ignore[misc]
            from app.db.bookings import list_dashboard_bookings
            from app.services import finance_reports as reports

            rows = [r for r in list_dashboard_bookings() if r.product not in ("tour", "visa") and not r.is_test]
            sales = reports.sales_in(rows, date_from, date_to, None)
            profit_map = reports.profits(sales)
            booking_profit = sum(p.profit_minor for p in profit_map.values() if p.profit_minor is not None)
            view.profit_not_known = sum(1 for p in profit_map.values() if p.profit_minor is None)
            sale_profit, _ = ops.sales_profit(start, end)
            view.total_profit = money(booking_profit + sale_profit)
        return view
    return await run_in_threadpool(build)


# ================================================================================================ Booking detail
def _require_booking_money(viewer: BackOfficeUser, *, cost: bool) -> None:
    if not (viewer.can(FINANCE) or viewer.can(RECORD_PAYMENTS)):
        raise HTTPException(403, "Needs the Finance or record payments permission.")
    if cost and not viewer.visibility.cost_and_margin:
        raise HTTPException(403, "Needs the cost and margin permission.")


class BillableRequest(BaseModel):
    billable_minor: int = Field(gt=0, le=100_000_000_000)
    supplier_id: str | None = Field(None, pattern=SUPPLIER_ID)
    note: str | None = Field(None, max_length=500)


class BillingView(BaseModel):
    billable_amount: BookingMoney
    supplier_id: str | None = None
    supplier_name: str | None = None
    settlement_method: Literal["fresh", "refund_credit"] | None = None
    refund_number: int | None = None
    credit_used: BookingMoney | None = None
    settled_at: datetime | None = None


def _billing_view(b: ops.Billing) -> BillingView:
    return BillingView(billable_amount=money(b.billable_minor), supplier_id=b.supplier_id, supplier_name=b.supplier_name,  # type: ignore[arg-type]
                       settlement_method=b.settlement_method, refund_number=b.refund_number,  # type: ignore[arg-type]
                       credit_used=money(b.credit_used_minor) if b.credit_used_minor else None, settled_at=b.settled_at)


@booking_router.put("/{reference}/supplier-billing", response_model=BillingView, responses={404: {}, 409: {}, 422: {}})
async def set_billable(viewer: Annotated[BackOfficeUser, Depends(require_back_office)], body: BillableRequest,
                       reference: str = PathParam(pattern=REFERENCE)) -> BillingView:
    """Issue #202: the supplier billable amount, the one figure the Fare and Payments tabs read. Editable until settled."""
    _require_booking_money(viewer, cost=True)
    return _billing_view(await _call(ops.set_billable, actor(viewer), reference, billable_minor=body.billable_minor, supplier_id=body.supplier_id,
                                     note=body.note))


class SettleRequest(BaseModel):
    method: Literal["fresh", "refund_credit"]
    refund_id: str | None = Field(None, max_length=36)


@booking_router.post("/{reference}/supplier-billing/settle", response_model=BillingView,
                     responses={404: {}, 409: {"description": "negative_balance (D52), already settled, refund closed."}, 422: {}})
async def settle(viewer: Annotated[BackOfficeUser, Depends(require_back_office)], body: SettleRequest,
                 reference: str = PathParam(pattern=REFERENCE)) -> BillingView:
    """Settle at the billable amount: fresh payment (the supplier balance pays) or a refund credit (D56). D52: no negative balance."""
    _require_booking_money(viewer, cost=True)
    return _billing_view(await _call(ops.settle, actor(viewer), reference, method=body.method, refund_id=body.refund_id))


class ShortfallRequest(BaseModel):
    reason_kind: Literal["discount", "goodwill", "channel_rate"]
    note: str = Field(min_length=1, max_length=500)


class ShortfallView(BaseModel):
    amount: BookingMoney
    reason_kind: Literal["discount", "goodwill", "channel_rate"]
    reason: str
    note: str
    recorded_at: datetime


@booking_router.post("/{reference}/payment-shortfall", response_model=ShortfallView, status_code=201, responses={404: {}, 409: {}, 422: {}})
async def accept_shortfall(viewer: Annotated[BackOfficeUser, Depends(require_back_office)], body: ShortfallRequest,
                           reference: str = PathParam(pattern=REFERENCE)) -> ShortfallView:
    """D57: accept the booking as paid with less received than its total, with the reason. Issuance can then go ahead."""
    _require_booking_money(viewer, cost=False)
    s = await _call(ops.accept_shortfall, actor(viewer), reference, reason_kind=body.reason_kind, note=body.note)
    return ShortfallView(amount=money(s.amount_minor), reason_kind=s.reason_kind, reason=ops.SHORTFALL_KINDS[s.reason_kind], note=s.note,  # type: ignore[arg-type]
                         recorded_at=s.recorded_at)


class SoldThroughRequest(BaseModel):
    sold_through: str | None = Field(None, max_length=160)


class SoldThroughView(BaseModel):
    sold_through: str | None = None


@booking_router.put("/{reference}/sold-through", response_model=SoldThroughView, responses={404: {}})
async def set_sold_through(viewer: Annotated[BackOfficeUser, Depends(require_back_office)], body: SoldThroughRequest,
                           reference: str = PathParam(pattern=REFERENCE)) -> SoldThroughView:
    """The reseller or channel the booking was sold through (not the customer). Empty clears it."""
    _require_booking_money(viewer, cost=False)
    return SoldThroughView(sold_through=await _call(ops.set_sold_through, actor(viewer), reference, body.sold_through))


# ============================================================================================ Agency wallets (D3)
class AgencyWalletView(BaseModel):
    agency_id: str
    agency_name: str
    agency_status: str
    balance: BookingMoney
    deposits: BookingMoney
    last_deposit_at: datetime | None = None
    low_threshold: BookingMoney | None = None
    low: bool | None = Field(None, description="Available amount below its low-balance level; None when no level is set.")
    unpaid_holds_count: int = 0
    unpaid_holds: BookingMoney | None = Field(None, description="Still due on running holds.")
    held: BookingMoney | None = Field(None, description="Set aside from the balance for running holds; None when there are none.")
    available: BookingMoney = Field(description="Balance less what is set aside.")


class AgencyWalletList(BaseModel):
    wallets: list[AgencyWalletView]
    total_balance: BookingMoney = Field(description="Money Travelian holds for agencies (wallet liability).")
    low_count: int
    pending_deposits: int | None = Field(None, description="Agency deposits waiting for Finance (the Wallets KPI). Left out when it can't be counted.")


def _agency_wallet_view(w: wallets.Wallet, holds: wallets.Holds | None = None) -> AgencyWalletView:
    holds = holds or wallets.Holds()
    return AgencyWalletView(agency_id=w.agency_id, agency_name=w.agency_name, agency_status=w.agency_status, balance=money(w.balance_minor),  # type: ignore[arg-type]
                            deposits=money(w.deposits_minor), last_deposit_at=w.last_deposit_at,  # type: ignore[arg-type]
                            low_threshold=money(w.low_minor), low=w.is_low(holds.held_minor),
                            unpaid_holds_count=holds.count, unpaid_holds=money(holds.due_minor) if holds.count else None,
                            held=money(holds.held_minor) if holds.count else None,
                            available=money(w.balance_minor - holds.held_minor))  # type: ignore[arg-type]


async def _agency_wallet_with_holds(w: wallets.Wallet) -> AgencyWalletView:
    holds = await _call(wallets.holds_summary, {w.agency_id: w.balance_minor}, w.agency_id)
    return _agency_wallet_view(w, holds.get(w.agency_id))


@router.get("/agency-wallets", response_model=AgencyWalletList)
async def agency_wallets(viewer: Annotated[BackOfficeUser, Depends(require_finance)]) -> AgencyWalletList:
    """Every B2B agency's prepaid wallet (D3: agencies only; B2C customers have none)."""
    items = await _call(wallets.wallets)
    holds = await _call(wallets.holds_summary, {w.agency_id: w.balance_minor for w in items})
    try:
        pending = await _call(deposit_store.pending_count)
    except HTTPException:
        pending = None
    views = [_agency_wallet_view(w, holds.get(w.agency_id)) for w in items]
    return AgencyWalletList(wallets=views, total_balance=money(sum(w.balance_minor for w in items)),  # type: ignore[arg-type]
                            low_count=sum(1 for v in views if v.low), pending_deposits=pending)


class AgencyWalletEntryView(BaseModel):
    at: datetime
    kind: Literal["deposit", "adjustment", "booking_payment"]
    amount: BookingMoney
    balance_after: BookingMoney
    reference: str | None = None
    reason: str | None = None
    account: str | None = None
    by_role: str | None = None


class AgencyWalletStatement(BaseModel):
    wallet: AgencyWalletView
    entries: list[AgencyWalletEntryView] = Field(description="Oldest first.")


@router.get("/agency-wallets/{agency_id}", response_model=AgencyWalletStatement, responses={404: {}})
async def agency_wallet_statement(viewer: Annotated[BackOfficeUser, Depends(require_finance)],
                                  agency_id: str = PathParam(max_length=128)) -> AgencyWalletStatement:
    w, entries = await _call(wallets.statement, agency_id)
    return AgencyWalletStatement(wallet=await _agency_wallet_with_holds(w), entries=[AgencyWalletEntryView(
        at=e.at, kind=e.kind, amount=money(e.amount_minor), balance_after=money(e.balance_minor), reference=e.reference,  # type: ignore[arg-type]
        reason=e.reason, account=e.account, by_role=e.by_role) for e in entries])


class AgencyLedgerEntryView(BaseModel):
    at: datetime
    kind: Literal["booking", "payment", "cancellation", "refund"]
    booking_reference: str
    note: str | None = None
    debit: BookingMoney
    credit: BookingMoney
    balance: BookingMoney = Field(description="Running balance owed by the agency; a minus is owed to the agency.")


class AgencyLedgerView(BaseModel):
    agency_id: str
    agency_name: str
    billed: BookingMoney
    paid: BookingMoney
    balance: BookingMoney
    wallet_balance: BookingMoney
    entries: list[AgencyLedgerEntryView] = Field(description="Newest first.")


@router.get("/agency-wallets/{agency_id}/ledger", response_model=AgencyLedgerView, responses={404: {}})
async def agency_account_ledger(viewer: Annotated[BackOfficeUser, Depends(require_finance)],
                                agency_id: str = PathParam(max_length=128)) -> AgencyLedgerView:
    """One agency's complete account with Travelian (bookings charged, payments, cancellations, refunds) and its wallet
    balance. The same figures the agency sees on its own Ledger."""
    w, _ = await _call(wallets.statement, agency_id)
    rows = await _call(wallets.account_ledger, agency_id)
    entries = [AgencyLedgerEntryView(at=r["at"], kind=r["kind"], booking_reference=r["reference"], note=r["note"],
                                     debit=money(r["debit_minor"]), credit=money(r["credit_minor"]), balance=money(r["balance_minor"]))  # type: ignore[arg-type]
               for r in reversed(rows)]
    return AgencyLedgerView(
        agency_id=w.agency_id, agency_name=w.agency_name,
        billed=money(sum(r["debit_minor"] for r in rows if r["kind"] == "booking")),  # type: ignore[arg-type]
        paid=money(sum(r["credit_minor"] for r in rows if r["kind"] == "payment")),  # type: ignore[arg-type]
        balance=money(rows[-1]["balance_minor"] if rows else 0), wallet_balance=money(w.balance_minor), entries=entries)  # type: ignore[arg-type]


class AgencyWalletEntryRequest(BaseModel):
    kind: Literal["deposit", "adjustment"]
    amount_minor: int = Field(ge=-100_000_000_000, le=100_000_000_000)
    reference: str | None = Field(None, max_length=120)
    reason: str | None = Field(None, max_length=500)
    occurred_at: datetime
    account_id: str | None = Field(None, max_length=36, description="Deposit: the Travelian account the money arrived in.")


@router.post("/agency-wallets/{agency_id}/entries", response_model=AgencyWalletView, status_code=201, responses={404: {}, 409: {}, 422: {}})
async def add_agency_wallet_entry(viewer: Annotated[BackOfficeUser, Depends(require_finance)], body: AgencyWalletEntryRequest,
                                  agency_id: str = PathParam(max_length=128)) -> AgencyWalletView:
    """A deposit (adds) or an adjustment (+/- with a reason). A wallet never goes below zero, and an adjustment can't take
    money set aside for held bookings."""
    return await _agency_wallet_with_holds(await _call(wallets.add_entry, actor(viewer), agency_id, kind=body.kind, amount_minor=body.amount_minor,
                                           reference=body.reference, reason=body.reason, occurred_at=body.occurred_at, account_id=body.account_id))


class AgencyWalletLowRequest(BaseModel):
    low_threshold_minor: int | None = Field(None, ge=0, le=100_000_000_000)


@router.put("/agency-wallets/{agency_id}/low", response_model=AgencyWalletView, responses={404: {}, 422: {}})
async def set_agency_wallet_low(viewer: Annotated[BackOfficeUser, Depends(require_finance)], body: AgencyWalletLowRequest,
                                agency_id: str = PathParam(max_length=128)) -> AgencyWalletView:
    return await _agency_wallet_with_holds(await _call(wallets.set_low, actor(viewer), agency_id, body.low_threshold_minor))
