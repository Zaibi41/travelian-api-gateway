"""Finance operations (migration 0037): Ticket Sale Entry, Supplier Refunds, booking supplier settlement, payment shortfall,
sold-through channel, Customer Dues, business/personal accounts, the Finance overview figures. Integer paisa.

Nothing here moves money or calls a supplier: it records what happened, checks it (D52 negative-balance block via
supplier_ledger.covers) and writes a finance_audit_log row in the same transaction. Profit is worked out here, never by
the page.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date, datetime, time, timedelta, timezone
from typing import NamedTuple
from zoneinfo import ZoneInfo
from uuid import uuid4

from sqlalchemy import text

from app.core.test_provider import TEST_PROVIDER, is_test_reference, not_test_sql
from app.db import agencies, finance, servicing, supplier_ledger as ledger

Refused = finance.FinanceRefused
PKT = ZoneInfo("Asia/Karachi")


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _today() -> date:
    return _now().astimezone(PKT).date()


def _sale_moment(day: date) -> datetime:
    """A time on a Sale date for a Booked on / Issued on that wasn't given: now when it is today, else midday (Pakistan time)."""
    if day == _today():
        return _now().astimezone(PKT).replace(microsecond=0)
    return datetime.combine(day, time(12, 0), tzinfo=PKT)


DOCUMENT_TYPES = ("PSPT", "NATI")
#: The moment an entry counts on in sales, reports, Customer Dues and the activity feed: its Sale date, at the time of day
#: Issued on / Booked on / entry has (for existing entries that is the very moment they were dated by before).
SALE_MOMENT = ("((t.sale_date + (COALESCE(t.issued_at, t.booked_at, t.submitted_at) AT TIME ZONE 'Asia/Karachi')::time)"
               " AT TIME ZONE 'Asia/Karachi')")
SALE_MOMENT_BARE = SALE_MOMENT.replace("t.", "")


def rupees(minor: int) -> str:
    return f"Rs {minor / 100:,.0f}" if minor % 100 == 0 else f"Rs {minor / 100:,.2f}"


# ================================================================================================== Ticket Sale Entry
CHANNELS = ("direct", "b2b", "other")
TICKET_STATUSES = ("issued", "on_hold", "awaiting_final_pnr")
#: Ticket statuses that move money (the supplier is paid for the seats): on hold moves nothing.
MOVES_MONEY = ("issued", "awaiting_final_pnr")
SUPPLIER_PAYMENTS = ("balance", "bank_transfer", "unpaid")
#: "Purchased from" source types, from the supplier's section. Hotel suppliers are not a ticket source.
SOURCE_TYPES = {"direct": "own_airline_id", "api": "b2b_partner", "b2b": "b2b_partner", "group": "group_supplier"}
MAX_PASSENGERS = 30


def split_total(total_minor: int, count: int) -> list[int]:
    """Issue 314 (Total for PNR): a total split equally across the passengers in whole rupees; what is left over (the
    rounding difference, and any paisa) goes to Passenger 1, so the shares add up to the total exactly.
    Rs 155,000 for 3: Rs 51,668, 51,666, 51,666."""
    if count <= 0:
        return []
    share = total_minor // 100 // count * 100
    return [total_minor - share * (count - 1)] + [share] * (count - 1)


def is_split_total(passengers) -> bool:
    """The passengers' amounts are a Total for PNR split (issue 314): shown again as the two totals when the entry is edited."""
    if len(passengers) < 2:
        return False
    return ([p.cost_minor for p in passengers] == split_total(sum(p.cost_minor for p in passengers), len(passengers))
            and [p.sale_minor for p in passengers] == split_total(sum(p.sale_minor for p in passengers), len(passengers)))


class Passenger(NamedTuple):
    name: str
    ticket_number: str | None
    cost_minor: int
    sale_minor: int
    #: Optional passenger document (Ticket Sale Entry step 1): "PSPT" (passport) or "NATI" (CNIC), as in the person form.
    document_type: str | None = None
    document_number: str | None = None
    document_expiry: date | None = None
    person_id: str | None = None


def mask_document(number: str | None) -> str | None:
    """Every role except Super Admin and Admin sees only the last 4 characters of a document number."""
    if not number:
        return None
    return "*" * max(len(number) - 4, 0) + number[-4:] if len(number) > 4 else "*" * len(number)


def is_masked(number: str | None) -> bool:
    return bool(number) and "*" in number  # type: ignore[operator]


@dataclass
class SaleInput:
    channel: str
    agency_id: str | None
    customer_person_id: str | None
    passenger_name: str | None
    travel_date: date | None
    route: str | None
    pnr: str | None
    supplier_id: str | None
    cost_minor: int
    sale_minor: int
    received_minor: int
    payment_account_id: str | None
    ticket_status: str
    notes: str | None
    supplier_payment: str | None = None
    supplier_paid_account_id: str | None = None
    supplier_paid_reference: str | None = None
    airline: str | None = None
    flight_number: str | None = None
    departure_at: datetime | None = None
    #: One per passenger; empty: one passenger (passenger_name) at cost_minor / sale_minor, as before migration 0053.
    passengers: tuple[Passenger, ...] = ()
    #: travelian#317: when it was booked (required), issued (status Issued only), the on-hold ticketing deadline (status On
    #: hold only) and the supplier's own booking reference.
    booked_at: datetime | None = None
    issued_at: datetime | None = None
    ticketing_deadline: datetime | None = None
    supplier_booking_ref: str | None = None
    #: travelian#546: the short note on a cash receipt; kept only while the customer paid in cash.
    cash_note: str | None = None
    #: travelian#565: "return" or "one_way"; None (an older caller): a return when any way back was sent.
    trip_type: str | None = None
    return_date: date | None = None
    return_flight_number: str | None = None
    return_departure_at: datetime | None = None
    #: The day the sale counts on (Pakistan time). None: the day Issued on / Booked on falls on, else today.
    sale_date: date | None = None
    #: Old sale: recorded only, it changes no balance. None: false (a correction keeps the stored value).
    old_sale: bool | None = None
    sale_date_given: bool = field(init=False, default=False)
    old_sale_given: bool = field(init=False, default=False)

    def __post_init__(self) -> None:
        """The entry's cost and sale price are the passengers' totals (worked out here, never taken from the page)."""
        self.passengers = tuple(Passenger(" ".join((p.name or "").split())[:160], (p.ticket_number or "").strip().upper()[:30] or None,
                                          p.cost_minor, p.sale_minor, p.document_type if p.document_type in DOCUMENT_TYPES else None,
                                          " ".join((p.document_number or "").split())[:40] or None, p.document_expiry,
                                          (p.person_id or "").strip()[:36] or None) for p in self.passengers)
        self.sale_date_given, self.old_sale_given = self.sale_date is not None, self.old_sale is not None
        self.old_sale = bool(self.old_sale)
        if self.passengers:
            self.cost_minor = sum(p.cost_minor for p in self.passengers)
            self.sale_minor = sum(p.sale_minor for p in self.passengers)
        if self.supplier_id and self.supplier_payment is None:
            self.supplier_payment = "balance"
        if self.supplier_payment != "bank_transfer":
            self.supplier_paid_account_id = self.supplier_paid_reference = None
        else:
            self.supplier_paid_reference = (self.supplier_paid_reference or "").strip()[:120] or None
        if self.ticket_status != "issued":
            self.issued_at = None
        if self.ticket_status != "on_hold":
            self.ticketing_deadline = None
        self.supplier_booking_ref = " ".join((self.supplier_booking_ref or "").split())[:40] or None
        self.cash_note = " ".join((self.cash_note or "").split())[:200] or None
        if self.departure_at is not None and self.travel_date is None:
            self.travel_date = (self.departure_at.astimezone(PKT) if self.departure_at.tzinfo else self.departure_at).date()  # the day in Pakistan
        if self.trip_type == "one_way":
            self.return_date = self.return_flight_number = self.return_departure_at = None
        elif self.trip_type is None:
            self.trip_type = "return" if (self.return_date or self.return_flight_number or self.return_departure_at) else "one_way"
        if self.return_departure_at is not None:
            back = self.return_departure_at
            self.return_date = (back.astimezone(PKT) if back.tzinfo else back).date()
        self.return_flight_number = (self.return_flight_number or "").replace(" ", "").upper()[:12] or None
        self._settle_sale_date()

    def _settle_sale_date(self) -> None:
        """The Sale date: given, else the day Issued on / Booked on falls on (as sales were dated before), else today. A date given
        also fills a Booked on (and Issued on, for an issued ticket) that wasn't."""
        if self.sale_date is None:
            when = self.issued_at or self.booked_at
            self.sale_date = (when.astimezone(PKT) if when.tzinfo else when).date() if when else _today()
        if self.sale_date_given:
            at = _sale_moment(self.sale_date)
            if self.booked_at is None:
                self.booked_at = at
            if self.ticket_status == "issued" and self.issued_at is None:
                self.issued_at = max(at, self.booked_at)

    def passenger_rows(self, customer: str | None) -> tuple[Passenger, ...]:
        if self.passengers:
            return self.passengers
        name = (customer or self.passenger_name or "").strip()[:160]
        return (Passenger(name, None, self.cost_minor, self.sale_minor),)


@dataclass
class SalePreview:
    profit_minor: int
    due_minor: int
    effects: list[str]
    problems: list[str]
    supplier_balance_after_minor: int | None = None


def _keep_cash_note(connection, sale: SaleInput) -> None:
    """A cash note goes only with money received in cash."""
    if sale.cash_note and not (sale.received_minor > 0 and sale.payment_account_id and connection.scalar(
            text("SELECT 1 FROM payment_accounts WHERE id = :i AND method = 'cash'"), {"i": sale.payment_account_id})):
        sale.cash_note = None


def _names(connection, sale: SaleInput) -> tuple[str | None, str | None, str | None, str | None]:
    """(customer name, agency name, supplier name, account label) for the ids given (None when unknown)."""
    customer = connection.scalar(text("SELECT NULLIF(TRIM(CONCAT(first_name, ' ', last_name)), '') FROM saved_people WHERE id = :i"),
                                 {"i": sale.customer_person_id}) if sale.customer_person_id else None
    agency = connection.scalar(text("SELECT name FROM agencies WHERE id = :i"), {"i": sale.agency_id}) if sale.agency_id else None
    supplier = connection.scalar(text("SELECT name FROM suppliers WHERE id = :i AND active"), {"i": sale.supplier_id}) if sale.supplier_id else None
    account = connection.scalar(text("SELECT label FROM payment_accounts WHERE id = :i"), {"i": sale.payment_account_id}) if sale.payment_account_id else None
    return customer, agency, supplier, account


#: A time "now" may be up to this far ahead (clocks differ a little between the browser and the server).
FUTURE_GRACE = timedelta(minutes=5)


def date_problems(booked_at: datetime | None, issued_at: datetime | None, status: str, deadline: datetime | None) -> list[str]:
    """travelian#317: Booked on is required; Issued on is required when the status is Issued and can't be earlier than Booked on;
    neither can be in the future. An on-hold ticket needs its ticketing deadline."""
    latest = _now() + FUTURE_GRACE
    problems = []
    if booked_at is None:
        problems.append("Enter when the ticket was booked (Booked on).")
    elif booked_at > latest:
        problems.append("Booked on can't be in the future.")
    if status == "issued":
        if issued_at is None:
            problems.append("Enter when the ticket was issued (Issued on).")
        elif issued_at > latest:
            problems.append("Issued on can't be in the future.")
        elif booked_at is not None and issued_at < booked_at:
            problems.append("Issued on can't be earlier than Booked on.")
    if status == "on_hold" and deadline is None:
        problems.append("Enter the ticketing deadline for the ticket on hold.")
    return problems


def _return_problems(sale: SaleInput, group: bool) -> list[str]:
    """travelian#565: what a return ticket still needs, and a way back that comes before the way out."""
    if sale.trip_type != "return":
        return []
    if group and not (sale.return_flight_number and sale.return_departure_at):
        return ["For a return group ticket, enter the return flight number and the return departure date and time."]
    if not sale.return_date:
        return ["Enter the return date, or choose One-way."]
    if sale.departure_at and sale.return_departure_at:
        if sale.return_departure_at <= sale.departure_at:
            return ["The return flight leaves before the outbound one. Check the return departure date and time."]
    elif sale.travel_date and sale.return_date < sale.travel_date:
        return ["The return date is before the travel date. Choose a return date on or after it."]
    return []


def preview_sale(sale: SaleInput, *, confirmed: bool) -> SalePreview:
    """What saving this entry will do ("This entry will also"), worked out here so the page shows the gateway's numbers."""
    with agencies.application_engine().begin() as connection:
        return _preview(connection, sale, confirmed)


def _preview(connection, sale: SaleInput, confirmed: bool, charged: int = 0) -> SalePreview:
    """charged: reissue, void and penalty charges the customer owes on this entry besides the sale price (travelian#495)."""
    customer, agency, supplier, account = _names(connection, sale)
    s = ledger.supplier(connection, sale.supplier_id) if supplier else None
    source = SOURCE_TYPES.get(s.section) if s else None
    group = source == "group_supplier"
    problems: list[str] = []
    if sale.channel not in CHANNELS:
        problems.append("Choose the channel.")
    if sale.channel == "b2b" and not agency:
        problems.append("Choose the B2B partner.")
    if not customer and not (sale.passenger_name or "").strip():
        problems.append("Find or add the customer.")
    # No supplier is "Travelian — Direct (no platform)": nothing is deducted. A supplier given must be a ticket source.
    if sale.supplier_id and (not supplier or source is None):
        problems.append("Choose who the ticket was purchased from.")
    if len(sale.passengers) > MAX_PASSENGERS:
        problems.append(f"An entry can have at most {MAX_PASSENGERS} passengers.")
    if any(not p.name for p in sale.passengers):
        problems.append("Enter each passenger's name.")
    if min([sale.cost_minor, sale.sale_minor, sale.received_minor] + [min(p.cost_minor, p.sale_minor) for p in sale.passengers]) < 0:
        problems.append("Amounts can't be negative.")
    if sale.received_minor > 0 and not account:
        problems.append("Choose the account the customer paid into.")
    if sale.received_minor > sale.sale_minor + charged:
        problems.append("The amount received is more than the sale price.")
    if sale.ticket_status not in TICKET_STATUSES:
        problems.append("Choose the ticket status.")
    problems += date_problems(sale.booked_at, sale.issued_at, sale.ticket_status, sale.ticketing_deadline)
    if sale.sale_date and sale.sale_date > _today():
        problems.append("The Sale date can't be in the future.")
    for p in sale.passengers:
        if p.person_id and not connection.scalar(text("SELECT 1 FROM saved_people WHERE id = :i"), {"i": p.person_id}):
            problems.append(f"{p.name or 'A passenger'}'s saved person was not found.")
    paid_from = None
    if supplier and source:
        if sale.supplier_payment not in SUPPLIER_PAYMENTS:
            problems.append("Choose how the supplier was paid.")
        elif source == "own_airline_id" and sale.supplier_payment != "balance":
            problems.append("A ticket from your own airline ID is paid from that ID's balance.")
        elif sale.supplier_payment == "bank_transfer" and not sale.old_sale:
            paid_from = connection.scalar(text("SELECT label FROM payment_accounts WHERE id = :i AND method <> 'cash'"),
                                          {"i": sale.supplier_paid_account_id}) if sale.supplier_paid_account_id else None
            if not paid_from:
                problems.append("Choose the bank account the supplier was paid from.")
            if not sale.supplier_paid_reference:
                problems.append("Enter the bank transfer's transaction reference.")
    if group:
        missing = [label for label, value in (("the group booking reference or temporary PNR", sale.pnr), ("the route", sale.route),
                                              ("the airline", sale.airline), ("the flight number", sale.flight_number),
                                              ("the departure date and time", sale.departure_at)) if not (str(value).strip() if value else None)]
        if missing:
            problems.append("For a group ticket, enter " + ", ".join(missing[:-1]) + (" and " if len(missing) > 1 else "") + missing[-1] + ".")
    problems += _return_problems(sale, group)
    profit, due = sale.sale_minor - sale.cost_minor, max(sale.sale_minor + charged - sale.received_minor, 0)
    effects: list[str] = []
    after = None
    who = customer or (sale.passenger_name or "").strip() or "the customer"
    count = len(sale.passengers)
    if not confirmed:
        effects.append("Be sent to Finance to confirm. Nothing below happens until Finance confirms it.")
    effects.append(f"Record a sale of {rupees(sale.sale_minor)} for {who}" + (f" ({count} passengers)" if count > 1 else "")
                   + (f", sold through {agency}" if agency else "") + ".")
    moves = sale.ticket_status in MOVES_MONEY
    if sale.old_sale:
        effects.append("Old sale, record only: no balance will change (supplier, airline ID, supplier wallet, unpaid to supplier, "
                       "supplier payable or account balance).")
    elif supplier and source and not moves:
        effects.append(f"Nothing is paid to {supplier} while the ticket is on hold.")
    elif supplier and source and sale.supplier_payment == "bank_transfer":
        effects.append(f"Record {rupees(sale.cost_minor)} paid to {supplier} by bank transfer" + (f" from {paid_from}" if paid_from else "")
                       + (f" (ref {sale.supplier_paid_reference})" if sale.supplier_paid_reference else "") + f"; {supplier}'s balance doesn't change.")
    elif supplier and source and sale.supplier_payment == "unpaid":
        effects.append(f"Add {rupees(sale.cost_minor)} to what Travelian owes {supplier} (Unpaid to supplier) until it is marked paid.")
    # Finance only (confirmed): the tracking date is a supplier balance figure, like the amounts below.
    elif confirmed and supplier and source and s is not None and s.balance_mode == "manual" and (b := ledger.balance(connection, s)).tracking_since is not None \
            and _ledger_at(sale) is not None and _ledger_at(sale) < b.tracking_since:  # type: ignore[operator]
        # travelian#317: the ledger dates it by Issued on; before the balance was tracked, its cost is in the opening balance.
        since = b.tracking_since.astimezone(PKT).strftime("%d %b %Y, %H:%M")
        effects.append(f"Not deduct anything from {supplier}'s balance: the ticket was issued before its balance tracking started "
                       f"({since}), so its cost is already in the opening balance. Check the Issued on date if that's wrong.")
    elif supplier and source:
        b = ledger.balance(connection, s) if s else None
        # Supplier balances are Finance figures: only Finance (who can see Supplier Balances) is shown the amounts.
        if b is not None and b.current_minor is not None and confirmed:
            after = b.current_minor - sale.cost_minor
            effects.append(f"Deduct {rupees(sale.cost_minor)} from {supplier}'s balance ({rupees(b.current_minor)} → {rupees(after)}).")
            if after < 0:
                problems.append(f"{supplier}'s balance would go below zero ({rupees(after)}). Top up {supplier} first.")  # D52
        elif not confirmed:
            # Nothing here depends on the balance, so a submission can't be used to probe it; Finance's confirm checks D52.
            effects.append(f"Deduct the cost from {supplier}'s balance when Finance confirms it (if the balance covers it).")
        elif s is not None and s.balance_mode == "api":
            problems.append(f"{supplier}'s balance hasn't been read yet. Refresh it on Supplier Balances first.")
        else:
            effects.append(f"Deduct {rupees(sale.cost_minor)} from {supplier}'s balance (its balance isn't set up yet).")
    else:
        effects.append("Travelian — Direct (no platform): no supplier balance changes.")
    if sale.ticket_status == "awaiting_final_pnr":
        effects.append("Show on the Dashboard under group bookings awaiting final PNR until the final PNR is recorded.")
    if sale.received_minor > 0 and account and not sale.old_sale:
        effects.append(f"Add {rupees(sale.received_minor)} to {account} (sales received).")
    if due > 0:
        effects.append(f"Add {rupees(due)} to Customer Dues until it is received.")
    effects.append(f"Profit: {rupees(profit)}." if profit >= 0 else f"Loss: {rupees(-profit)}.")
    return SalePreview(profit, due, effects, problems, after)


@dataclass
class Sale:
    id: str
    number: int
    channel: str
    agency_id: str | None
    agency_name: str | None
    customer_person_id: str | None
    passenger_name: str
    travel_date: date | None
    route: str | None
    pnr: str | None
    supplier_id: str | None
    supplier_name: str | None
    cost_minor: int
    sale_minor: int
    received_minor: int
    payment_account_id: str | None
    payment_account: str | None
    ticket_status: str
    state: str
    notes: str | None
    submitted_by_user_id: str | None
    submitted_by_role: str | None
    submitted_at: datetime
    confirmed_by_user_id: str | None
    confirmed_at: datetime | None
    rejected_reason: str | None
    corrects_sale_id: str | None = None
    corrects_number: int | None = None
    corrected_by_number: int | None = None
    reversed_at: datetime | None = None
    correction_reason: str | None = None
    supplier_type: str | None = None
    supplier_payment: str | None = None
    supplier_paid_account_id: str | None = None
    supplier_paid_account: str | None = None
    supplier_paid_reference: str | None = None
    supplier_paid_at: datetime | None = None
    airline: str | None = None
    flight_number: str | None = None
    departure_at: datetime | None = None
    final_pnr: str | None = None
    has_ticket_pdf: bool = False
    passengers: tuple[Passenger, ...] = ()
    booked_at: datetime | None = None
    issued_at: datetime | None = None
    ticketing_deadline: datetime | None = None
    supplier_booking_ref: str | None = None
    cash_note: str | None = None
    #: travelian#495: reissue, void and penalty charges added to what the customer owes, and those Travelian bears.
    customer_charges_minor: int = 0
    borne_charges_minor: int = 0
    #: travelian#565: a return ticket's way back (no return date: one-way).
    return_date: date | None = None
    return_flight_number: str | None = None
    return_departure_at: datetime | None = None
    #: Paid by the customer against a voided entry's fees (migration 0078).
    fee_received_minor: int = 0
    #: Migration 0085: the day the sale counts on, and whether it is recorded only (no balance changes).
    sale_date: date | None = None
    old_sale: bool = False

    @property
    def trip_type(self) -> str:
        return "return" if self.return_date else "one_way"

    @property
    def profit_minor(self) -> int:
        return self.sale_minor - self.cost_minor - self.borne_charges_minor

    @property
    def due_minor(self) -> int:
        if self.state == "deleted" and (self.customer_charges_minor or self.fee_received_minor):  # voided: only the fees are owed
            return max(self.customer_charges_minor - self.fee_received_minor, 0)
        return max(self.sale_minor + self.customer_charges_minor - self.received_minor, 0)


_SALE_SELECT = """SELECT t.*, a.name AS agency_name, s.name AS supplier_name, s.section AS supplier_section, p.label AS account_label,
  sp.label AS supplier_paid_label, r.name AS role_name,
  o.number AS corrects_number, (SELECT c.number FROM ticket_sale_entries c WHERE c.corrects_sale_id = t.id) AS corrected_by_number
  FROM ticket_sale_entries t LEFT JOIN agencies a ON a.id = t.agency_id LEFT JOIN suppliers s ON s.id = t.supplier_id
  LEFT JOIN payment_accounts p ON p.id = t.payment_account_id LEFT JOIN payment_accounts sp ON sp.id = t.supplier_paid_account_id
  LEFT JOIN users u ON u.id = t.submitted_by_user_id
  LEFT JOIN roles r ON r.id = u.role_id LEFT JOIN ticket_sale_entries o ON o.id = t.corrects_sale_id"""


def _passengers(connection, sale_ids: list[str]) -> dict[str, tuple[Passenger, ...]]:
    found: dict[str, list[Passenger]] = {}
    if sale_ids:
        for r in connection.execute(text("SELECT sale_id, name, ticket_number, cost_minor, sale_minor, document_type, document_number, document_expiry,"
                                         " saved_person_id FROM ticket_sale_passengers"
                                         " WHERE sale_id = ANY(:ids) ORDER BY sale_id, position"), {"ids": sale_ids}).all():
            found.setdefault(r[0], []).append(Passenger(r[1], r[2], r[3], r[4], r[5], r[6], r[7], r[8]))
    return {k: tuple(v) for k, v in found.items()}


def _sale(row, passengers: tuple[Passenger, ...] = ()) -> Sale:
    return Sale(row["id"], row["number"], row["channel"], row["agency_id"], row["agency_name"], row["customer_person_id"], row["passenger_name"],
                row["travel_date"], row["route"], row["pnr"], row["supplier_id"], row["supplier_name"], row["cost_minor"], row["sale_minor"],
                row["received_minor"], row["payment_account_id"], row["account_label"], row["ticket_status"], row["state"], row["notes"],
                row["submitted_by_user_id"], row["role_name"], row["submitted_at"], row["confirmed_by_user_id"], row["confirmed_at"],
                row["rejected_reason"], row["corrects_sale_id"], row["corrects_number"], row["corrected_by_number"], row["reversed_at"],
                row["correction_reason"], SOURCE_TYPES.get(row["supplier_section"]) if row["supplier_section"] else None,
                row["supplier_payment"], row["supplier_paid_account_id"], row["supplier_paid_label"], row["supplier_paid_reference"],
                row["supplier_paid_at"], row["airline"], row["flight_number"], row["departure_at"], row["final_pnr"], bool(row["ticket_pdf_key"]),
                passengers, booked_at=row["booked_at"], issued_at=row["issued_at"], ticketing_deadline=row["ticketing_deadline"],
                supplier_booking_ref=row["supplier_booking_ref"], cash_note=row["cash_note"], return_date=row["return_date"],
                return_flight_number=row["return_flight_number"], return_departure_at=row["return_departure_at"],
                sale_date=row["sale_date"], old_sale=row["old_sale"])


def _with_charges(connection, sales: list[Sale]) -> list[Sale]:
    charges = servicing.for_entries(connection, [s.id for s in sales])
    receipts = servicing.fee_receipts(connection, [s.id for s in sales if s.state == "deleted"])
    for s in sales:
        s.fee_received_minor = receipts.get(s.id, (0, None))[0]
        if s.id in charges:
            s.customer_charges_minor = servicing.charged_to_customer(charges[s.id])
            s.borne_charges_minor = servicing.borne_by_travelian(charges[s.id])
    return sales


def _read_sale(connection, sale_id: str) -> Sale:
    row = connection.execute(text(_SALE_SELECT + " WHERE t.id = :id"), {"id": sale_id}).mappings().one()
    return _with_charges(connection, [_sale(row, _passengers(connection, [sale_id]).get(sale_id, ()))])[0]


def _write_passengers(connection, sale_id: str, passengers: tuple[Passenger, ...]) -> None:
    connection.execute(text("DELETE FROM ticket_sale_passengers WHERE sale_id = :s"), {"s": sale_id})
    for position, p in enumerate(passengers, start=1):
        connection.execute(text("INSERT INTO ticket_sale_passengers (id, sale_id, position, name, ticket_number, cost_minor, sale_minor,"
                                " document_type, document_number, document_expiry, saved_person_id)"
                                " VALUES (:id, :s, :pos, :n, :tn, :c, :sl, :dt, :dn, :de, :sp)"),
                           {"id": str(uuid4()), "s": sale_id, "pos": position, "n": p.name, "tn": p.ticket_number, "c": p.cost_minor, "sl": p.sale_minor,
                            "dt": p.document_type, "dn": p.document_number, "de": p.document_expiry, "sp": p.person_id})


def _insert_sale(connection, sale: SaleInput, *, state: str, submitted_by: str | None, submitted_at: datetime, confirmed_by: str | None,
                 confirmed_at: datetime | None, corrects_sale_id: str | None = None, carried: dict | None = None) -> str:
    customer, *_ = _names(connection, sale)
    sale_id = str(uuid4())
    carried = carried or {}
    connection.execute(text(
        "INSERT INTO ticket_sale_entries (id, channel, agency_id, customer_person_id, passenger_name, travel_date, route, pnr, supplier_id,"
        " cost_minor, sale_minor, received_minor, payment_account_id, ticket_status, state, notes, submitted_by_user_id, submitted_at,"
        " confirmed_by_user_id, confirmed_at, corrects_sale_id, supplier_payment, supplier_paid_account_id, supplier_paid_reference,"
        " supplier_paid_at, supplier_paid_by_user_id, airline, flight_number, departure_at, final_pnr, ticket_pdf_key,"
        " booked_at, issued_at, ticketing_deadline, supplier_booking_ref, cash_note, return_date, return_flight_number, return_departure_at, sale_date, old_sale)"
        " VALUES (:id, :ch, :ag, :cp, :pn, :td, :rt, :pnr, :sup, :cost, :sale, :rec, :acc,"
        " :ts, :state, :notes, :u, :sat, :cu, :cat, :corr, :spay, :spacc, :spref, :spat, :spby, :al, :fn, :dep, :fpnr, :pdf,"
        " :bat, :iat, :tdl, :sref, :cnote, :rd, :rfn, :rdep, :sd, :old)"),
        {"id": sale_id, **_detail_values(sale, customer), **_money_values(sale), "state": state, "u": submitted_by,
         "sat": submitted_at, "cu": confirmed_by, "cat": confirmed_at, "corr": corrects_sale_id,
         "spat": submitted_at if sale.supplier_payment == "bank_transfer" else None,
         "spby": submitted_by if sale.supplier_payment == "bank_transfer" else None,
         "fpnr": carried.get("final_pnr"), "pdf": carried.get("ticket_pdf_key")})
    _write_passengers(connection, sale_id, sale.passenger_rows(customer))
    return sale_id


def _money_values(sale: SaleInput) -> dict:
    return {"sup": sale.supplier_id, "cost": sale.cost_minor, "sale": sale.sale_minor, "rec": sale.received_minor, "acc": sale.payment_account_id,
            "ts": sale.ticket_status, "spay": sale.supplier_payment if sale.supplier_id else None, "spacc": sale.supplier_paid_account_id,
            "spref": sale.supplier_paid_reference, "old": bool(sale.old_sale)}


def _detail_values(sale: SaleInput, customer: str | None) -> dict:
    """The columns a details-only correction may change, cleaned as when the entry is first saved."""
    return {"ch": sale.channel, "ag": sale.agency_id if sale.channel == "b2b" else None, "cp": sale.customer_person_id,
            "pn": (customer or (sale.passenger_name or "")).strip()[:160], "td": sale.travel_date, "rt": (sale.route or "").strip()[:80] or None,
            "pnr": (sale.pnr or "").strip().upper()[:20] or None, "notes": (sale.notes or "").strip() or None,
            "al": " ".join((sale.airline or "").split())[:80] or None, "fn": (sale.flight_number or "").replace(" ", "").upper()[:12] or None,
            "dep": sale.departure_at, "bat": sale.booked_at, "iat": sale.issued_at, "tdl": sale.ticketing_deadline, "sref": sale.supplier_booking_ref,
            "cnote": sale.cash_note, "rd": sale.return_date, "rfn": sale.return_flight_number, "rdep": sale.return_departure_at,
            "sd": sale.sale_date}


def _problem_code(problems: list[str]) -> tuple[int, str]:
    negative = any("below zero" in p or "hasn't been read" in p for p in problems)
    return (409, ledger.NEGATIVE) if negative else (422, "invalid_sale")


def _ledger_at(sale: SaleInput) -> datetime | None:
    """The date the supplier ledger gives an entry (travelian#317): Issued on, else Booked on."""
    return sale.issued_at or sale.booked_at


def _deducts(sale: SaleInput) -> bool:
    return bool(sale.supplier_id) and sale.ticket_status in MOVES_MONEY and sale.supplier_payment == "balance" and not sale.old_sale


FULL_DOCUMENT_ROLES = ("super_admin", "admin")


def check_old_sale_role(role: str | None, sale: SaleInput) -> None:
    """Only Super Admin and Admin may set or change Old sale."""
    if sale.old_sale and role not in FULL_DOCUMENT_ROLES:
        raise Refused(403, "Only a Super Admin or Admin can record an old sale.", "old_sale_not_allowed")


def _drop_masked_documents(sale: SaleInput, stored: tuple[Passenger, ...], full: bool = True) -> None:
    """A masked number is never saved over the real one: a masked value, or any value from a role that only sees the masked
    number, keeps the number stored for that passenger (none stored: none)."""
    rows = []
    for index, p in enumerate(sale.passengers):
        old = stored[index].document_number if index < len(stored) else None
        if is_masked(p.document_number) or (not full and index < len(stored)):
            p = p._replace(document_number=old)
        rows.append(p)
    sale.passengers = tuple(rows)


def create_sale(actor: finance.Actor, sale: SaleInput, *, finance_role: bool) -> Sale:
    """Finance (D55): saved confirmed at once (the supplier deduction, if any, checked against D52 first). Other staff: saved
    pending, for Finance to confirm; nothing is deducted until then."""
    check_old_sale_role(actor.role, sale)
    _drop_masked_documents(sale, ())
    with agencies.application_engine().begin() as connection:
        if sale.supplier_id and not sale.old_sale:
            ledger.lock(connection, sale.supplier_id)
        _keep_cash_note(connection, sale)
        preview = _preview(connection, sale, finance_role)
        if preview.problems:
            status, code = _problem_code(preview.problems)
            raise Refused(status, " ".join(preview.problems), code)
        if finance_role and _deducts(sale):
            ledger.covers(connection, sale.supplier_id, sale.cost_minor, what="This sale")  # type: ignore[arg-type]
        now = _now()
        sale_id = _insert_sale(connection, sale, state="confirmed" if finance_role else "pending", submitted_by=actor.user_id, submitted_at=now,
                               confirmed_by=actor.user_id if finance_role else None, confirmed_at=now if finance_role else None)
        finance.audit(connection, actor, "ticket_sale_recorded" if finance_role else "ticket_sale_submitted", "ticket_sale", sale_id,
                      after={"cost_minor": sale.cost_minor, "sale_minor": sale.sale_minor, "received_minor": sale.received_minor,
                             "supplier_id": sale.supplier_id, "supplier_payment": sale.supplier_payment, "ticket_status": sale.ticket_status,
                             "passengers": len(sale.passenger_rows(None)), "sale_date": sale.sale_date.isoformat(), "old_sale": bool(sale.old_sale)})
        return _read_sale(connection, sale_id)


def confirm_sale(actor: finance.Actor, sale_id: str) -> Sale:
    with agencies.application_engine().begin() as connection:
        row = connection.execute(text("SELECT * FROM ticket_sale_entries WHERE id = :id FOR UPDATE"), {"id": sale_id}).mappings().one_or_none()
        if row is None:
            raise Refused(404, "Ticket sale not found.", "not_found")
        if row["state"] != "pending":
            raise Refused(409, "Only a sale waiting for Finance can be confirmed.", "not_pending")
        if row["supplier_id"] and row["ticket_status"] in MOVES_MONEY and (row["supplier_payment"] or "balance") == "balance" and not row["old_sale"]:
            ledger.lock(connection, row["supplier_id"])
            ledger.covers(connection, row["supplier_id"], row["cost_minor"], what="Confirming this sale")
        connection.execute(text("UPDATE ticket_sale_entries SET state = 'confirmed', confirmed_by_user_id = :u, confirmed_at = :n WHERE id = :id"),
                           {"u": actor.user_id, "n": _now(), "id": sale_id})
        finance.audit(connection, actor, "ticket_sale_confirmed", "ticket_sale", sale_id, before={"state": "pending"}, after={"state": "confirmed"})
        return _read_sale(connection, sale_id)


def reject_sale(actor: finance.Actor, sale_id: str, reason: str) -> Sale:
    if not (reason or "").strip():
        raise Refused(422, "Say why the sale is rejected.", "reason_required")
    with agencies.application_engine().begin() as connection:
        state = connection.scalar(text("SELECT state FROM ticket_sale_entries WHERE id = :id FOR UPDATE"), {"id": sale_id})
        if state is None:
            raise Refused(404, "Ticket sale not found.", "not_found")
        if state != "pending":
            raise Refused(409, "Only a sale waiting for Finance can be rejected.", "not_pending")
        connection.execute(text("UPDATE ticket_sale_entries SET state = 'rejected', rejected_reason = :r WHERE id = :id"),
                           {"r": reason.strip(), "id": sale_id})
        finance.audit(connection, actor, "ticket_sale_rejected", "ticket_sale", sale_id, before={"state": "pending"}, after={"state": "rejected"},
                      reason=reason.strip())
        return _read_sale(connection, sale_id)


# Corrections (Super Admin only; the route decides who may call these). A confirmed entry is never deleted.
MONEY_FIELDS = ("cost_minor", "sale_minor", "received_minor", "supplier_id", "payment_account_id", "ticket_status", "supplier_payment",
                "supplier_paid_account_id", "supplier_paid_reference", "old_sale")
DETAIL_FIELDS = ("channel", "agency_id", "customer_person_id", "passenger_name", "travel_date", "route", "pnr", "notes", "airline", "flight_number",
                 "departure_at", "return_date", "return_flight_number", "return_departure_at", "booked_at", "issued_at", "ticketing_deadline",
                 "supplier_booking_ref", "cash_note", "sale_date", "passengers")
FIELD_LABELS = {"cost_minor": "cost", "sale_minor": "sale price", "received_minor": "amount received", "supplier_id": "purchased from",
                "payment_account_id": "customer paid into", "ticket_status": "status", "supplier_payment": "how the supplier was paid",
                "supplier_paid_account_id": "how the supplier was paid", "supplier_paid_reference": "how the supplier was paid",
                "channel": "channel", "agency_id": "B2B partner", "customer_person_id": "customer", "passenger_name": "customer",
                "travel_date": "travel date", "route": "route", "pnr": "PNR", "notes": "notes", "airline": "airline", "flight_number": "flight number",
                "departure_at": "departure", "booked_at": "booked on", "issued_at": "issued on", "ticketing_deadline": "ticketing deadline",
                "supplier_booking_ref": "supplier booking reference", "cash_note": "cash note", "passengers": "passengers",
                "return_date": "return date", "return_flight_number": "return flight number", "return_departure_at": "return departure",
                "sale_date": "sale date", "old_sale": "old sale"}
_DETAIL_KEYS = {"channel": "ch", "agency_id": "ag", "customer_person_id": "cp", "passenger_name": "pn", "travel_date": "td", "route": "rt",
                "pnr": "pnr", "notes": "notes", "airline": "al", "flight_number": "fn", "departure_at": "dep", "booked_at": "bat", "issued_at": "iat",
                "ticketing_deadline": "tdl", "supplier_booking_ref": "sref", "cash_note": "cnote", "return_date": "rd",
                "return_flight_number": "rfn", "return_departure_at": "rdep", "sale_date": "sd"}


def _stored_as_input(connection, row) -> SaleInput:
    passengers = _passengers(connection, [row["id"]]).get(row["id"], ())
    return SaleInput(channel=row["channel"], agency_id=row["agency_id"], customer_person_id=row["customer_person_id"],
                     passenger_name=row["passenger_name"], travel_date=row["travel_date"], route=row["route"], pnr=row["pnr"],
                     supplier_id=row["supplier_id"], cost_minor=row["cost_minor"], sale_minor=row["sale_minor"], received_minor=row["received_minor"],
                     payment_account_id=row["payment_account_id"], ticket_status=row["ticket_status"], notes=row["notes"],
                     supplier_payment=row["supplier_payment"], supplier_paid_account_id=row["supplier_paid_account_id"],
                     supplier_paid_reference=row["supplier_paid_reference"], airline=row["airline"], flight_number=row["flight_number"],
                     departure_at=row["departure_at"], passengers=passengers, booked_at=row["booked_at"], issued_at=row["issued_at"],
                     ticketing_deadline=row["ticketing_deadline"], supplier_booking_ref=row["supplier_booking_ref"], cash_note=row["cash_note"],
                     return_date=row["return_date"], return_flight_number=row["return_flight_number"], return_departure_at=row["return_departure_at"],
                     sale_date=row["sale_date"], old_sale=row["old_sale"])


def _changes(connection, before: SaleInput, after: SaleInput) -> tuple[list[str], list[str]]:
    """(money fields changed, detail fields changed), comparing the cleaned values that would be stored."""
    customer, *_ = _names(connection, after)
    stored, wanted = _detail_values(before, None), _detail_values(after, customer)
    details = [f for f in DETAIL_FIELDS if f != "passengers" and stored[_DETAIL_KEYS[f]] != wanted[_DETAIL_KEYS[f]]]
    if [p[:2] + p[4:] for p in before.passenger_rows(None)] != [p[:2] + p[4:] for p in after.passenger_rows(customer)] \
            or [(p.cost_minor, p.sale_minor) for p in before.passenger_rows(None)] != [(p.cost_minor, p.sale_minor) for p in after.passenger_rows(customer)]:
        details.append("passengers")
    money_changed = [f for f in MONEY_FIELDS if getattr(before, f) != getattr(after, f)]
    return money_changed, details


def _locked(connection, sale_id: str, states: tuple[str, ...], refusal: str):
    row = connection.execute(text("SELECT * FROM ticket_sale_entries WHERE id = :id FOR UPDATE"), {"id": sale_id}).mappings().one_or_none()
    if row is None or row["state"] == "deleted":
        raise Refused(404, "Ticket sale not found.", "not_found")
    if row["state"] not in states:
        raise Refused(409, refusal, "not_editable")
    return row


def _reverse(connection, actor: finance.Actor, row, reason: str, now: datetime) -> None:
    connection.execute(text("UPDATE ticket_sale_entries SET state = 'reversed', reversed_at = :n, reversed_by_user_id = :u, correction_reason = :r"
                            " WHERE id = :id"), {"n": now, "u": actor.user_id, "r": reason, "id": row["id"]})


def _audit_values(sale: SaleInput, fields: list[str]) -> dict:
    return {f: _jsonable(getattr(sale, f)) for f in fields}


def _correction(connection, actor: finance.Actor, sale_id: str, sale: SaleInput, reason: str) -> tuple[SalePreview, str | None]:
    """Works out (and, run in a transaction that commits, applies) a correction. Returns the preview and the resulting entry id."""
    row = _locked(connection, sale_id, ("confirmed", "pending"), "Only a confirmed or pending sale can be edited.")
    for supplier_id in sorted({s for s in (row["supplier_id"], sale.supplier_id) if s}):
        ledger.lock(connection, supplier_id)
    before = _stored_as_input(connection, row)
    if not sale.old_sale_given:  # an edit that doesn't mention Old sale keeps it as it is
        sale.old_sale = before.old_sale
    elif (sale.old_sale or before.old_sale) and actor.role not in FULL_DOCUMENT_ROLES:
        raise Refused(403, "Only a Super Admin or Admin can set or change Old sale.", "old_sale_not_allowed")
    if not sale.sale_date_given and (sale.issued_at, sale.booked_at) == (before.issued_at, before.booked_at):
        sale.sale_date = before.sale_date  # an edit that doesn't mention the Sale date keeps it
    _drop_masked_documents(sale, before.passengers, full=actor.role in FULL_DOCUMENT_ROLES)
    _keep_cash_note(connection, sale)
    money_changed, details = _changes(connection, before, sale)
    if not money_changed and not details:
        return SalePreview(sale.sale_minor - sale.cost_minor, max(sale.sale_minor - sale.received_minor, 0), [], ["Nothing has been changed."]), None
    now = _now()
    pending = row["state"] == "pending"
    charges = servicing.for_entries(connection, [sale_id]).get(sale_id, [])
    charged = servicing.charged_to_customer(charges)
    passed_on = sum(c.passed_on_minor for c in charges)
    if passed_on:  # travelian#495: the charges follow the entry, so it can't move to another payer while someone holds them
        old = servicing.entry_payer(connection, before.channel, before.agency_id, before.passenger_name)
        new = servicing.entry_payer(connection, sale.channel, sale.agency_id, sale.passenger_name)
        if (old.kind, old.agency_id) != (new.kind, new.agency_id):
            return SalePreview(sale.sale_minor - sale.cost_minor, max(sale.sale_minor - sale.received_minor, 0), [], [
                f"{rupees(passed_on)} of reissue, void or penalty charges is charged to {old.name or 'the customer'}. "
                "Reverse those charges (enter them with a minus) before changing who the ticket is for."]), None
    if not money_changed or pending:
        # In place: details only (nothing moves), or a pending entry (nothing posted until Finance confirms, which checks D52).
        p = _preview(connection, sale, not pending, charged)
        problems = [x for x in p.problems if not ("below zero" in x or "hasn't been read" in x)]
        changed = money_changed + details
        names = list(dict.fromkeys(FIELD_LABELS[f] for f in changed))
        effects = [f"Update entry #{row['number']} in place: {', '.join(names)}."]
        moves = None  # travelian#317: a date change can bring the deduction into the supplier's balance or take it out
        if not pending and _deducts(sale) and _ledger_at(sale) != _ledger_at(before):
            now_in = ledger.counts_at(connection, sale.supplier_id, _ledger_at(sale))  # type: ignore[arg-type]
            was_in = ledger.counts_at(connection, sale.supplier_id, _ledger_at(before))  # type: ignore[arg-type]
            supplier_name = _names(connection, sale)[2] or "the supplier"
            if now_in and not was_in:
                moves = f"Deduct {rupees(sale.cost_minor)} from {supplier_name}'s balance: the new date is after its balance tracking started."
            elif was_in and not now_in:
                moves = (f"Give {rupees(sale.cost_minor)} back to {supplier_name}'s balance: the new date is before its balance tracking "
                         "started, so the cost counts as part of the opening balance.")
        effects += p.effects if pending else [moves] if moves else ["No balance, account or profit changes."]
        if problems:
            return SalePreview(p.profit_minor, p.due_minor, effects, problems), None
        if not pending and _deducts(sale) and _ledger_at(sale) != _ledger_at(before) \
                and ledger.counts_at(connection, sale.supplier_id, _ledger_at(sale)) and not ledger.counts_at(connection, sale.supplier_id, _ledger_at(before)):  # type: ignore[arg-type]
            # The new date brings the deduction into the balance: the same negative-balance check as a new entry (D52).
            ledger.covers(connection, sale.supplier_id, sale.cost_minor, what="The new date")  # type: ignore[arg-type]
        customer, *_ = _names(connection, sale)
        connection.execute(text("UPDATE ticket_sale_entries SET channel = :ch, agency_id = :ag, customer_person_id = :cp, passenger_name = :pn,"
                                " travel_date = :td, route = :rt, pnr = :pnr, notes = :notes, airline = :al, flight_number = :fn, departure_at = :dep,"
                                " supplier_id = :sup, cost_minor = :cost, sale_minor = :sale, received_minor = :rec, payment_account_id = :acc,"
                                " ticket_status = :ts, supplier_payment = :spay, supplier_paid_account_id = :spacc, supplier_paid_reference = :spref,"
                                " booked_at = :bat, issued_at = :iat, supplier_booking_ref = :sref, cash_note = :cnote,"
                                " return_date = :rd, return_flight_number = :rfn, return_departure_at = :rdep, sale_date = :sd, old_sale = :old,"
                                " deadline_alerted_at = CASE WHEN ticketing_deadline IS DISTINCT FROM :tdl THEN NULL ELSE deadline_alerted_at END,"
                                " ticketing_deadline = :tdl WHERE id = :id"),
                           {**_detail_values(sale, customer), **_money_values(sale), "id": sale_id})
        _write_passengers(connection, sale_id, sale.passenger_rows(customer))
        finance.audit(connection, actor, "ticket_sale_corrected", "ticket_sale", sale_id, reason=reason,
                      before=_audit_values(before, changed), after=_audit_values(sale, changed))
        return SalePreview(p.profit_minor, p.due_minor, effects, []), sale_id
    # Money changed: reverse the original (it leaves every balance), then the corrected entry is checked and saved like a new one.
    _reverse(connection, actor, row, reason, now)
    p = _preview(connection, sale, True, charged)
    effects = [f"Reverse entry #{row['number']}: its {rupees(row['cost_minor'])} cost, {rupees(row['sale_minor'])} sale and "
               f"{rupees(row['received_minor'])} received come out of every balance."] + p.effects
    if p.problems:
        return SalePreview(p.profit_minor, p.due_minor, effects, p.problems, p.supplier_balance_after_minor), None
    if _deducts(sale):
        ledger.covers(connection, sale.supplier_id, sale.cost_minor, what="The corrected sale")  # type: ignore[arg-type]
    new_id = _insert_sale(connection, sale, state="confirmed", submitted_by=row["submitted_by_user_id"], submitted_at=row["submitted_at"],
                          confirmed_by=actor.user_id, confirmed_at=now, corrects_sale_id=sale_id,
                          carried={"final_pnr": row["final_pnr"], "ticket_pdf_key": row["ticket_pdf_key"]})
    changed = money_changed + details
    finance.audit(connection, actor, "ticket_sale_reversed", "ticket_sale", sale_id, reason=reason, before={"state": "confirmed"},
                  after={"state": "reversed", "corrected_by": new_id})
    finance.audit(connection, actor, "ticket_sale_correction_recorded", "ticket_sale", new_id, reason=reason,
                  before=_audit_values(before, changed), after=_audit_values(sale, changed))
    return SalePreview(p.profit_minor, p.due_minor, effects, [], p.supplier_balance_after_minor), new_id


def _jsonable(value):
    if isinstance(value, Passenger):  # the audit log never holds a document number
        return [value.name, value.ticket_number, value.cost_minor, value.sale_minor]
    if isinstance(value, (date, datetime)):
        return value.isoformat()
    if isinstance(value, tuple):
        return [_jsonable(v) for v in value]
    return value


def preview_correction(sale_id: str, sale: SaleInput, actor: finance.Actor) -> SalePreview:
    """What correcting this entry would do, worked out against the real balances and then rolled back: nothing is saved."""
    with agencies.application_engine().begin() as connection:
        savepoint = connection.begin_nested()
        try:
            return _correction(connection, actor, sale_id, sale, "preview")[0]
        finally:
            savepoint.rollback()


def correct_sale(actor: finance.Actor, sale_id: str, sale: SaleInput, reason: str) -> Sale:
    """Super Admin correction of a confirmed entry. Details only: changed in place. Money: the original is reversed and a
    corrected confirmed entry saved in its place (same submitter and date), checked against D52 like a new one. Logged."""
    reason = (reason or "").strip()
    if not reason:
        raise Refused(422, "Say why the entry is being corrected.", "reason_required")
    with agencies.application_engine().begin() as connection:
        preview, result_id = _correction(connection, actor, sale_id, sale, reason)
        if result_id is None:
            status, code = _problem_code(preview.problems)
            if preview.problems == ["Nothing has been changed."]:
                status, code = 422, "no_change"
            raise Refused(status, " ".join(preview.problems), code)
        return _read_sale(connection, result_id)


def delete_sale(actor: finance.Actor, sale_id: str, reason: str, action: str = "ticket_sale_voided") -> Sale:
    """Super Admin void. The row is kept (stored state "deleted"): it leaves the list and every balance (a confirmed, issued entry's
    supplier deduction is given back, shown on that supplier's ledger). The audit log keeps the whole entry as it was.
    Its reissue, void and penalty charges stay as recorded (travelian#495): a void fee remains charged and in the supplier,
    bank and profit records."""
    reason = (reason or "").strip()
    if not reason:
        raise Refused(422, "Say why the entry is being voided.", "reason_required")
    with agencies.application_engine().begin() as connection:
        row = _locked(connection, sale_id, ("confirmed", "pending", "rejected"), "A corrected entry can't be voided; void the corrected one.")
        if row["supplier_id"]:
            ledger.lock(connection, row["supplier_id"])
        connection.execute(text("UPDATE ticket_sale_entries SET state = 'deleted', reversed_at = :n, reversed_by_user_id = :u, correction_reason = :r"
                                " WHERE id = :id"), {"n": _now(), "u": actor.user_id, "r": reason, "id": sale_id})
        entry = {k: _jsonable(v) for k, v in _stored_as_input(connection, row).__dict__.items()}
        finance.audit(connection, actor, action, "ticket_sale", sale_id, reason=reason,
                      before={**entry, "number": row["number"], "state": row["state"]}, after={"state": "deleted"})
        return _read_sale(connection, sale_id)


#: The list's Purchased from filter value for entries with no supplier (Travelian — Direct, no platform).
NO_PLATFORM = "none"


def list_sales(*, state: str | None = None, supplier: str | None = None, issued_from: datetime | None = None, issued_to: datetime | None = None,
               limit: int = 100) -> list[Sale]:
    """supplier: only entries purchased from that supplier; NO_PLATFORM: only entries with none (Travelian — Direct).
    issued_from / issued_to: only entries issued in [from, to) (travelian#317)."""
    where = " WHERE t.state = :s" if state else " WHERE t.state <> 'deleted'"
    if issued_from is not None:
        where += f" AND {SALE_MOMENT} >= :ifrom"
    if issued_to is not None:
        where += f" AND {SALE_MOMENT} < :ito"
    if supplier == NO_PLATFORM:
        where += " AND t.supplier_id IS NULL"
    elif supplier:
        where += " AND t.supplier_id = :sup"
    with agencies.application_engine().begin() as connection:
        rows = connection.execute(text(_SALE_SELECT + where + " ORDER BY t.submitted_at DESC, t.number DESC LIMIT :l"),
                                  {"s": state, "sup": supplier, "ifrom": issued_from, "ito": issued_to, "l": limit}).mappings().all()
        passengers = _passengers(connection, [r["id"] for r in rows])
        return _with_charges(connection, [_sale(r, passengers.get(r["id"], ())) for r in rows])


def sale_with_history(number: int) -> tuple[Sale, list[dict]] | None:
    """One entry by its number, and the audit log's events for it and the entries it corrected or was corrected by, oldest
    first (frontend issue 472). Only who, what, when and why: the before and after values hold costs and are not read."""
    with agencies.application_engine().begin() as connection:
        row = connection.execute(text(_SALE_SELECT + " WHERE t.number = :n"), {"n": number}).mappings().one_or_none()
        if row is None:
            return None
        sale = _with_charges(connection, [_sale(row, _passengers(connection, [row["id"]]).get(row["id"], ()))])[0]
        events = connection.execute(text(
            "WITH RECURSIVE earlier AS (SELECT id, corrects_sale_id FROM ticket_sale_entries WHERE id = :id"
            "   UNION SELECT t.id, t.corrects_sale_id FROM ticket_sale_entries t JOIN earlier e ON t.id = e.corrects_sale_id),"
            " chain AS (SELECT id FROM earlier"
            "   UNION SELECT t.id FROM ticket_sale_entries t JOIN chain c ON t.corrects_sale_id = c.id)"
            " SELECT l.at, l.action, l.actor_role, l.reason, coalesce(nullif(u.display_name, ''), u.email) AS actor_name, t.number"
            " FROM finance_audit_log l JOIN ticket_sale_entries t ON t.id = l.entity_id LEFT JOIN users u ON u.id = l.actor_user_id"
            " WHERE l.entity_type = 'ticket_sale' AND l.entity_id IN (SELECT id FROM chain) ORDER BY l.at, l.id"),
            {"id": sale.id}).mappings().all()
    return sale, [dict(event) for event in events]


def _visible(connection, sale_id: str, own_user_id: str | None, states: tuple[str, ...]):
    """The entry, locked; own_user_id: a user without Finance may act only on entries they submitted (as they see only those)."""
    row = connection.execute(text("SELECT * FROM ticket_sale_entries WHERE id = :id FOR UPDATE"), {"id": sale_id}).mappings().one_or_none()
    if row is None or row["state"] == "deleted" or (own_user_id is not None and row["submitted_by_user_id"] != own_user_id):
        raise Refused(404, "Ticket sale not found.", "not_found")
    if row["state"] not in states:
        raise Refused(409, "Only a confirmed entry or one waiting for Finance can be updated.", "not_editable")
    return row


def record_final_pnr(actor: finance.Actor, sale_id: str, *, final_pnr: str, tickets: dict[int, str | None], ticket_pdf_key: str | None,
                     own_user_id: str | None, issued_at: datetime | None = None) -> Sale:
    """A group ticket's final PNR (from the supplier, usually about a day before departure), the passengers' ticket numbers and
    the ticket PDF. An entry awaiting its final PNR becomes Issued; that moves no money (both statuses already count).
    Recorded in place and logged; a correction keeps them. issued_at (travelian#317): when the ticket was issued; required
    when the entry becomes Issued here, otherwise it replaces the recorded one only when given."""
    final_pnr = (final_pnr or "").strip().upper()
    if not 5 <= len(final_pnr) <= 20 or not final_pnr.isalnum():
        raise Refused(422, "Enter the final PNR (5 to 20 letters and numbers).", "invalid_final_pnr")
    with agencies.application_engine().begin() as connection:
        row = _visible(connection, sale_id, own_user_id, ("confirmed", "pending"))
        positions = {r[0] for r in connection.execute(text("SELECT position FROM ticket_sale_passengers WHERE sale_id = :s"), {"s": sale_id}).all()}
        if set(tickets) - positions:
            raise Refused(422, "A ticket number was given for a passenger who isn't on this entry.", "unknown_passenger")
        for position, number in tickets.items():
            connection.execute(text("UPDATE ticket_sale_passengers SET ticket_number = :n WHERE sale_id = :s AND position = :p"),
                               {"n": (number or "").strip().upper()[:30] or None, "s": sale_id, "p": position})
        if ticket_pdf_key and ticket_pdf_key != row["ticket_pdf_key"]:
            _claim_upload(connection, ticket_pdf_key, actor.user_id, sale_id)
        status = "issued" if row["ticket_status"] == "awaiting_final_pnr" else row["ticket_status"]
        issued = (issued_at or row["issued_at"]) if status == "issued" else None
        if status == "issued":
            problems = date_problems(row["booked_at"], issued, status, None)
            if problems:
                raise Refused(422, " ".join(problems), "invalid_dates")
        before_at, after_at = row["issued_at"] or row["booked_at"], issued or row["booked_at"]
        if row["state"] == "confirmed" and row["supplier_id"] and row["ticket_status"] in MOVES_MONEY and (row["supplier_payment"] or "balance") == "balance" \
                and not row["old_sale"] and after_at != before_at and ledger.counts_at(connection, row["supplier_id"], after_at) \
                and not ledger.counts_at(connection, row["supplier_id"], before_at):
            ledger.lock(connection, row["supplier_id"])
            ledger.covers(connection, row["supplier_id"], row["cost_minor"], what="The issue date")
        pdf = ticket_pdf_key or row["ticket_pdf_key"]
        connection.execute(text("UPDATE ticket_sale_entries SET final_pnr = :f, ticket_status = :ts, ticket_pdf_key = :k, issued_at = :i WHERE id = :id"),
                           {"f": final_pnr, "ts": status, "k": pdf, "i": issued, "id": sale_id})
        finance.audit(connection, actor, "ticket_sale_final_pnr_recorded", "ticket_sale", sale_id,
                      before={"final_pnr": row["final_pnr"], "ticket_status": row["ticket_status"], "issued_at": _jsonable(row["issued_at"])},
                      after={"final_pnr": final_pnr, "ticket_status": status, "issued_at": _jsonable(issued), "ticket_numbers": len([n for n in tickets.values() if n]),
                             "ticket_pdf": bool(pdf)})
        return _read_sale(connection, sale_id)


UPLOAD_VALID = timedelta(days=1)


def record_upload(asset_key: str, user_id: str) -> None:
    """A ticket PDF upload link was signed for this user: only they may attach it (once)."""
    with agencies.application_engine().begin() as connection:
        connection.execute(text("INSERT INTO ticket_pdf_uploads (asset_key, user_id) VALUES (:k, :u)"), {"k": asset_key, "u": user_id})


def _claim_upload(connection, asset_key: str, user_id: str, sale_id: str) -> None:
    """The key must be one this user uploaded in the last day and not attached to another entry; it is then this entry's."""
    row = connection.execute(text("SELECT user_id, created_at, claimed_sale_id FROM ticket_pdf_uploads WHERE asset_key = :k FOR UPDATE"),
                             {"k": asset_key}).mappings().one_or_none()
    if row is None or row["user_id"] != user_id or row["created_at"] < _now() - UPLOAD_VALID \
            or row["claimed_sale_id"] not in (None, sale_id):
        raise Refused(422, "Upload the ticket PDF again, then save.", "invalid_ticket_pdf")
    connection.execute(text("UPDATE ticket_pdf_uploads SET claimed_sale_id = :s WHERE asset_key = :k"), {"s": sale_id, "k": asset_key})


def ticket_pdf_key(sale_id: str, own_user_id: str | None) -> str:
    with agencies.application_engine().begin() as connection:
        row = _visible(connection, sale_id, own_user_id, ("confirmed", "pending", "rejected", "reversed"))
    if not row["ticket_pdf_key"]:
        raise Refused(404, "No ticket PDF has been uploaded for this entry.", "no_ticket_pdf")
    return row["ticket_pdf_key"]


@dataclass
class WhatsAppMessage:
    phone: str | None
    text: str


def whatsapp_message(sale_id: str, own_user_id: str | None) -> WhatsAppMessage:
    """The message staff send the customer on WhatsApp once the final PNR is in (they press send; nothing is sent from here)."""
    with agencies.application_engine().begin() as connection:
        row = _visible(connection, sale_id, own_user_id, ("confirmed", "pending"))
        if not row["final_pnr"]:
            raise Refused(409, "Record the final PNR first.", "no_final_pnr")
        phone = connection.scalar(text("SELECT phone_normalized FROM saved_people WHERE id = :i"), {"i": row["customer_person_id"]}) \
            if row["customer_person_id"] else None
        passengers = _passengers(connection, [sale_id]).get(sale_id, ())
    lines = [f"Dear {row['passenger_name']},", "", "Your ticket is confirmed.", f"PNR: {row['final_pnr']}"]
    flight = " ".join(v for v in (row["airline"], row["flight_number"]) if v)
    if flight or row["route"]:
        lines.append("Flight: " + " · ".join(v for v in (flight, row["route"]) if v))
    if row["departure_at"]:
        lines.append("Departure: " + row["departure_at"].astimezone(PKT).strftime("%d %b %Y, %H:%M"))
    if row["booked_at"]:
        lines.append("Booked on: " + row["booked_at"].astimezone(PKT).strftime("%d %b %Y, %H:%M"))
    if row["issued_at"]:
        lines.append("Ticket issued: " + row["issued_at"].astimezone(PKT).strftime("%d %b %Y, %H:%M"))
    for p in passengers:
        lines.append(f"{p.name}: ticket {p.ticket_number}" if p.ticket_number else p.name)
    lines += ["", "Thank you for choosing Travelian."]
    return WhatsAppMessage(phone=phone or None, text="\n".join(lines))


# ======================================================================================================= Unpaid to supplier
@dataclass
class Payable:
    sale_id: str
    number: int
    supplier_id: str
    supplier_name: str
    passenger_name: str
    pnr: str | None
    route: str | None
    amount_minor: int
    since: datetime
    #: travelian#495: reissue, void and penalty charges still to be transferred (not the ticket's own cost).
    charges: bool = False


def supplier_payables() -> list[Payable]:
    """Confirmed entries whose supplier hasn't been paid yet ("Not paid yet"), and their airline charges not yet transferred,
    oldest first. On-hold tickets owe nothing."""
    with agencies.application_engine().begin() as connection:
        rows = connection.execute(text(
            "SELECT t.id, t.number, t.supplier_id, s.name, t.passenger_name, t.pnr, t.route, t.cost_minor, t.confirmed_at"
            " FROM ticket_sale_entries t JOIN suppliers s ON s.id = t.supplier_id"
            " WHERE t.state = 'confirmed' AND t.supplier_payment = 'unpaid' AND t.ticket_status IN ('issued', 'awaiting_final_pnr') AND NOT t.old_sale"
            " ORDER BY t.confirmed_at, t.number")).all()
        charges = servicing.owed_by_bank(connection)
    return sorted([Payable(*r) for r in rows] + [Payable(**r, charges=True) for r in charges], key=lambda p: (p.since, p.number))


def mark_supplier_paid(actor: finance.Actor, sale_id: str, *, account_id: str, reference: str) -> Sale:
    """Finance: an unpaid supplier cost paid by bank transfer. It leaves Unpaid to supplier and comes out of the account."""
    reference = (reference or "").strip()[:120]
    if not reference:
        raise Refused(422, "Enter the bank transfer's transaction reference.", "reference_required")
    with agencies.application_engine().begin() as connection:
        row = _visible(connection, sale_id, None, ("confirmed",))
        if row["old_sale"]:
            raise Refused(409, "This is an old sale, recorded only: no supplier payment is recorded on it.", "old_sale")
        if row["supplier_payment"] != "unpaid":
            raise Refused(409, "This entry's supplier isn't waiting to be paid.", "not_unpaid")
        if not connection.scalar(text("SELECT 1 FROM payment_accounts WHERE id = :a AND method <> 'cash'"), {"a": account_id}):
            raise Refused(422, "Choose the bank account the supplier was paid from.", "invalid_account")
        connection.execute(text("UPDATE ticket_sale_entries SET supplier_payment = 'bank_transfer', supplier_paid_account_id = :a,"
                                " supplier_paid_reference = :r, supplier_paid_at = :n, supplier_paid_by_user_id = :u WHERE id = :id"),
                           {"a": account_id, "r": reference, "n": _now(), "u": actor.user_id, "id": sale_id})
        finance.audit(connection, actor, "ticket_sale_supplier_paid", "ticket_sale", sale_id, before={"supplier_payment": "unpaid"},
                      after={"supplier_payment": "bank_transfer", "supplier_paid_account_id": account_id, "reference": reference,
                             "amount_minor": row["cost_minor"]})
        return _read_sale(connection, sale_id)


def supplier_payments_awaiting_issue() -> int | None:
    """gateway#86: supplier payments made whose ticket isn't issued yet: Ticket Sale Entries awaiting the final PNR (supplier paid
    from its balance or by bank transfer), and settled bookings not ticketed (cancelled, expired and test bookings left out).
    None when no supplier payment has ever been recorded."""
    with agencies.application_engine().begin() as connection:
        row = connection.execute(text(
            "WITH paid AS ("
            " SELECT ticket_status = 'awaiting_final_pnr' AS waiting FROM ticket_sale_entries"
            "  WHERE state = 'confirmed' AND supplier_id IS NOT NULL AND COALESCE(supplier_payment, 'balance') <> 'unpaid'"
            "   AND ticket_status IN ('issued', 'awaiting_final_pnr') AND NOT old_sale"
            " UNION ALL"
            " SELECT b.issuance_status IS DISTINCT FROM 'issued' AND b.booking_status NOT IN ('ticket_issued', 'cancelled', 'expired')"
            "  FROM booking_supplier_billing g JOIN bookings b ON b.id = g.booking_id WHERE g.settled_at IS NOT NULL AND NOT b.is_test"
            ") SELECT count(*), count(*) FILTER (WHERE waiting) FROM paid")).one()
    return row[1] if row[0] else None


@dataclass
class AwaitingFinalPnr:
    number: int
    departure_at: datetime | None
    route: str | None
    airline: str | None
    flight_number: str | None
    customer: str
    agency: str | None
    supplier_name: str | None
    return_departure_at: datetime | None = None
    return_flight_number: str | None = None


def awaiting_final_pnr(now: datetime, own_user_id: str | None = None) -> list[AwaitingFinalPnr]:
    """Group Ticket Sale Entries (confirmed or waiting for Finance) still waiting for the final PNR that haven't left yet.
    own_user_id: a viewer without Finance sees only the entries they submitted (as on Ticket Sale Entry)."""
    with agencies.application_engine().begin() as connection:
        rows = connection.execute(text(
            "SELECT t.number, t.departure_at, t.route, t.airline, t.flight_number, t.passenger_name, a.name, s.name,"
            " t.return_departure_at, t.return_flight_number"
            " FROM ticket_sale_entries t LEFT JOIN agencies a ON a.id = t.agency_id LEFT JOIN suppliers s ON s.id = t.supplier_id"
            " WHERE t.ticket_status = 'awaiting_final_pnr' AND t.state IN ('confirmed', 'pending')"
            " AND (t.departure_at IS NULL OR t.departure_at >= :now)"
            " AND (CAST(:u AS text) IS NULL OR t.submitted_by_user_id = :u)"), {"now": now, "u": own_user_id}).all()
    return [AwaitingFinalPnr(*r) for r in rows]


# =================================================================================================== Supplier Refunds
REFUND_FLOW = {"requested": ("chased", "received", "written_off"), "chased": ("received", "written_off"), "received": (), "written_off": ()}
REFUND_OPEN = ("requested", "chased")


@dataclass
class SupplierRefund:
    id: str
    number: int
    supplier_id: str
    supplier_name: str
    booking_reference: str | None
    reference: str | None
    amount_minor: int
    applied_minor: int
    reason: str
    status: str
    opened_on: date
    status_changed_at: datetime
    status_note: str | None

    @property
    def remaining_minor(self) -> int:
        return self.amount_minor - self.applied_minor

    def days_outstanding(self, today: date) -> int:
        return (today - self.opened_on).days


_REFUND_SELECT = """SELECT r.*, s.name AS supplier_name, b.reference AS booking_reference,
  COALESCE((SELECT SUM(a.amount_minor) FROM supplier_refund_applications a WHERE a.refund_id = r.id), 0)::bigint AS applied
  FROM supplier_refunds r JOIN suppliers s ON s.id = r.supplier_id LEFT JOIN bookings b ON b.id = r.booking_id"""


def _refund(row) -> SupplierRefund:
    return SupplierRefund(row["id"], row["number"], row["supplier_id"], row["supplier_name"], row["booking_reference"], row["reference"],
                          row["amount_minor"], row["applied"], row["reason"], row["status"], row["opened_on"], row["status_changed_at"],
                          row["status_note"])


def open_refund(actor: finance.Actor, *, supplier_id: str, booking_reference: str | None, reference: str | None, amount_minor: int,
                reason: str, opened_on: date | None) -> SupplierRefund:
    if amount_minor <= 0:
        raise Refused(422, "Enter the amount the supplier owes back.", "invalid_amount")
    if not (reason or "").strip():
        raise Refused(422, "Say why the supplier owes this refund.", "reason_required")
    with agencies.application_engine().begin() as connection:
        if ledger.supplier(connection, supplier_id) is None:
            raise Refused(422, "Choose the supplier.", "unknown_supplier")
        booking_id = None
        if (booking_reference or "").strip():
            if is_test_reference(booking_reference):
                raise Refused(409, "This is a test booking: it isn't part of Finance.", "test_booking")
            booking_id = connection.scalar(text("SELECT id FROM bookings WHERE reference = :r"), {"r": booking_reference.strip().upper()})
            if booking_id is None:
                raise Refused(422, f"No booking {booking_reference.strip().upper()}.", "unknown_booking")
        refund_id = str(uuid4())
        connection.execute(text(
            "INSERT INTO supplier_refunds (id, supplier_id, booking_id, reference, amount_minor, reason, opened_on, created_by_user_id)"
            " VALUES (:id, :s, :b, :ref, :a, :r, COALESCE(:o, CURRENT_DATE), :u)"),
            {"id": refund_id, "s": supplier_id, "b": booking_id, "ref": (reference or "").strip()[:64] or None, "a": amount_minor,
             "r": reason.strip(), "o": opened_on, "u": actor.user_id})
        finance.audit(connection, actor, "supplier_refund_opened", "supplier_refund", refund_id, booking_id=booking_id,
                      after={"supplier_id": supplier_id, "amount_minor": amount_minor}, reason=reason.strip())
        return _refund(connection.execute(text(_REFUND_SELECT + " WHERE r.id = :id"), {"id": refund_id}).mappings().one())


def move_refund(actor: finance.Actor, refund_id: str, status: str, note: str | None) -> SupplierRefund:
    with agencies.application_engine().begin() as connection:
        row = connection.execute(text(_REFUND_SELECT + " WHERE r.id = :id FOR UPDATE OF r"), {"id": refund_id}).mappings().one_or_none()
        if row is None:
            raise Refused(404, "Supplier refund not found.", "not_found")
        if status not in REFUND_FLOW.get(row["status"], ()):
            raise Refused(409, f"A {row['status'].replace('_', ' ')} refund can't move to {status.replace('_', ' ')}.", "invalid_status")
        if status == "written_off" and not (note or "").strip():
            raise Refused(422, "Say why it is written off.", "reason_required")
        connection.execute(text("UPDATE supplier_refunds SET status = :s, status_note = :n, status_changed_at = :t WHERE id = :id"),
                           {"s": status, "n": (note or "").strip() or None, "t": _now(), "id": refund_id})
        finance.audit(connection, actor, "supplier_refund_status", "supplier_refund", refund_id, before={"status": row["status"]},
                      after={"status": status}, reason=(note or "").strip() or None)
        return _refund(connection.execute(text(_REFUND_SELECT + " WHERE r.id = :id"), {"id": refund_id}).mappings().one())


def list_refunds(*, status: str | None = None, supplier_id: str | None = None) -> list[SupplierRefund]:
    where, params = [], {}
    if status:
        where.append("r.status = :st")
        params["st"] = status
    if supplier_id:
        where.append("r.supplier_id = :sup")
        params["sup"] = supplier_id
    with agencies.application_engine().begin() as connection:
        rows = connection.execute(text(_REFUND_SELECT + (" WHERE " + " AND ".join(where) if where else "") + " ORDER BY r.opened_on, r.number"),
                                  params).mappings().all()
    return [_refund(r) for r in rows]


# ======================================================================== Booking: supplier billable amount and settlement
@dataclass
class Billing:
    billable_minor: int | None
    supplier_id: str | None
    supplier_name: str | None
    settlement_method: str | None
    refund_number: int | None
    credit_used_minor: int
    settled_at: datetime | None
    note: str | None


def billing(booking_id: str, connection=None) -> Billing | None:
    sql = text("SELECT g.*, s.name AS supplier_name, r.number AS refund_number FROM booking_supplier_billing g LEFT JOIN suppliers s ON s.id = g.supplier_id"
               " LEFT JOIN supplier_refunds r ON r.id = g.refund_id WHERE g.booking_id = :b")

    def read(conn):
        row = conn.execute(sql, {"b": booking_id}).mappings().one_or_none()
        if row is None:
            return None
        return Billing(row["billable_minor"], row["supplier_id"], row["supplier_name"], row["settlement_method"], row["refund_number"],
                       row["credit_used_minor"], row["settled_at"], row["note"])
    if connection is not None:
        return read(connection)
    with agencies.application_engine().begin() as conn:
        return read(conn)


def _booking(connection, reference: str):
    if is_test_reference(reference):  # travelian#380: no supplier money, shortfall or sales channel on a test booking
        raise Refused(409, "This is a test booking: it isn't part of Finance.", "test_booking")
    row = connection.execute(text("SELECT id, reference, provider_id, total_minor, currency, supplier_cost_minor FROM bookings WHERE reference = :r"
                                  " FOR UPDATE"), {"r": reference.strip().upper()}).mappings().one_or_none()
    if row is None:
        raise Refused(404, "Booking not found.", "not_found")
    return row


def set_billable(actor: finance.Actor, reference: str, *, billable_minor: int, supplier_id: str | None, note: str | None) -> Billing:
    """The supplier billable amount (issue #202): what the supplier actually bills, independent of the hold-time fare. Editable
    until settled; the Fare and Payments tabs read it."""
    if billable_minor <= 0:
        raise Refused(422, "Enter the amount the supplier bills.", "invalid_amount")
    with agencies.application_engine().begin() as connection:
        booking = _booking(connection, reference)
        current = billing(booking["id"], connection)
        if current and current.settled_at:
            raise Refused(409, "The supplier payment is already settled. Record a correction on the Fare tab instead.", "already_settled")
        supplier_id = supplier_id or (current.supplier_id if current else None) or _default_supplier(connection, booking["provider_id"])
        if supplier_id and ledger.supplier(connection, supplier_id) is None:
            raise Refused(422, "Choose the supplier from the list.", "unknown_supplier")
        connection.execute(text(
            "INSERT INTO booking_supplier_billing (booking_id, billable_minor, supplier_id, note, updated_by_user_id, updated_at)"
            " VALUES (:b, :a, :s, :n, :u, clock_timestamp()) ON CONFLICT (booking_id) DO UPDATE SET billable_minor = EXCLUDED.billable_minor,"
            " supplier_id = EXCLUDED.supplier_id, note = EXCLUDED.note, updated_by_user_id = EXCLUDED.updated_by_user_id, updated_at = EXCLUDED.updated_at"),
            {"b": booking["id"], "a": billable_minor, "s": supplier_id, "n": (note or "").strip() or None, "u": actor.user_id})
        finance.audit(connection, actor, "supplier_billable_set", "booking", booking["reference"], booking_id=booking["id"],
                      before={"billable_minor": current.billable_minor if current else None}, after={"billable_minor": billable_minor, "supplier_id": supplier_id},
                      reason=(note or "").strip() or None)
        return billing(booking["id"], connection)  # type: ignore[return-value]


def _default_supplier(connection, provider_id: str | None) -> str | None:
    if not provider_id:
        return None
    return connection.scalar(text("SELECT id FROM suppliers WHERE id = :p"), {"p": provider_id})


def settle(actor: finance.Actor, reference: str, *, method: str, refund_id: str | None) -> Billing:
    """Settle the supplier payment at the billable amount: fresh payment (the supplier's balance pays it) or a refund credit
    (that refund's remaining credit pays what it can; the balance pays the rest). D52: refused when the balance would go
    below zero. The booking's supplier charges are set to the billable amount (append-only: a reversal row and a new row),
    so the Fare tab's supplier charge, the profit and the supplier ledger all show the billed figure."""
    if method not in ("fresh", "refund_credit"):
        raise Refused(422, "Choose how the supplier was paid.", "invalid_method")
    with agencies.application_engine().begin() as connection:
        booking = _booking(connection, reference)
        current = billing(booking["id"], connection)
        if current is None or not current.billable_minor:
            raise Refused(422, "Enter the supplier billable amount first.", "billable_required")
        if current.settled_at:
            raise Refused(409, "The supplier payment is already settled.", "already_settled")
        if not current.supplier_id:
            raise Refused(422, "Choose which supplier billed this booking.", "supplier_required")
        ledger.lock(connection, current.supplier_id)
        credit, refund = 0, None
        if method == "refund_credit":
            if not refund_id:
                raise Refused(422, "Choose the refund credit to use.", "refund_required")
            refund = connection.execute(text(_REFUND_SELECT + " WHERE r.id = :id FOR UPDATE OF r"), {"id": refund_id}).mappings().one_or_none()
            if refund is None:
                raise Refused(404, "Supplier refund not found.", "unknown_refund")
            if refund["supplier_id"] != current.supplier_id:
                raise Refused(422, "That refund credit is with another supplier.", "refund_other_supplier")
            if refund["status"] not in REFUND_OPEN:
                raise Refused(409, "That refund is no longer held as credit by the supplier.", "refund_closed")
            credit = min(refund["amount_minor"] - refund["applied"], current.billable_minor)
            if credit <= 0:
                raise Refused(409, "That refund credit is used up.", "refund_used_up")
        ledger.covers(connection, current.supplier_id, current.billable_minor, credit_minor=credit, what="Settling this booking")
        now = _now()
        if credit:
            connection.execute(text("INSERT INTO supplier_refund_applications (id, refund_id, booking_id, amount_minor, applied_by_user_id, applied_at)"
                                    " VALUES (:id, :r, :b, :a, :u, :t)"),
                               {"id": str(uuid4()), "r": refund_id, "b": booking["id"], "a": credit, "u": actor.user_id, "t": now})
            if refund["amount_minor"] - refund["applied"] - credit == 0:
                # Used up as credit: the supplier has paid it back in kind.
                connection.execute(text("UPDATE supplier_refunds SET status = 'received', status_note = :n, status_changed_at = :t WHERE id = :id"),
                                   {"n": f"Applied in full as credit (booking {booking['reference']}).", "t": now, "id": refund_id})
        # Charges: reverse what is recorded per supplier, then the billable amount for the supplier that billed.
        for provider, total in connection.execute(text("SELECT provider_id, SUM(amount_minor)::bigint FROM supplier_charges WHERE booking_id = :b"
                                                       f" AND source NOT IN {finance.SERVICING_SQL}"  # travelian#495: stay on top of it
                                                       " GROUP BY provider_id HAVING SUM(amount_minor) <> 0"), {"b": booking["id"]}).all():
            connection.execute(text("INSERT INTO supplier_charges (id, booking_id, provider_id, amount_minor, currency, source, reason, recorded_by_user_id,"
                                    " recorded_at) VALUES (:id, :b, :p, :a, :c, 'manual', :r, :u, :t)"),
                               {"id": str(uuid4()), "b": booking["id"], "p": provider, "a": -total, "c": booking["currency"],
                                "r": f"{ledger.SETTLEMENT_REASON}: replaced by the supplier billable amount", "u": actor.user_id, "t": now})
        connection.execute(text("INSERT INTO supplier_charges (id, booking_id, provider_id, amount_minor, currency, source, reason, recorded_by_user_id, recorded_at)"
                                " VALUES (:id, :b, :p, :a, :c, 'manual', :r, :u, :t)"),
                           {"id": str(uuid4()), "b": booking["id"], "p": current.supplier_id, "a": current.billable_minor, "c": booking["currency"],
                            "r": f"{ledger.SETTLEMENT_REASON} ({'refund credit' if credit else 'fresh payment'})", "u": actor.user_id, "t": now})
        connection.execute(text("UPDATE booking_supplier_billing SET settlement_method = :m, refund_id = :r, credit_used_minor = :c, settled_at = :t,"
                                " settled_by_user_id = :u WHERE booking_id = :b"),
                           {"m": method, "r": refund_id if credit else None, "c": credit, "t": now, "u": actor.user_id, "b": booking["id"]})
        finance.audit(connection, actor, "supplier_payment_settled", "booking", booking["reference"], booking_id=booking["id"],
                      after={"billable_minor": current.billable_minor, "method": method, "credit_used_minor": credit, "supplier_id": current.supplier_id})
        return billing(booking["id"], connection)  # type: ignore[return-value]


# ========================================================================================= Booking: payment shortfall
SHORTFALL_KINDS = {"discount": "Discount", "goodwill": "Goodwill", "channel_rate": "Negotiated channel rate"}


@dataclass
class Shortfall:
    amount_minor: int
    reason_kind: str
    note: str
    recorded_by_user_id: str | None
    recorded_at: datetime


def shortfall(booking_id: str, connection=None) -> Shortfall | None:
    sql = text("SELECT amount_minor, reason_kind, note, recorded_by_user_id, recorded_at FROM booking_payment_shortfalls WHERE booking_id = :b")
    if connection is not None:
        row = connection.execute(sql, {"b": booking_id}).one_or_none()
    else:
        with agencies.application_engine().begin() as conn:
            row = conn.execute(sql, {"b": booking_id}).one_or_none()
    return Shortfall(*row) if row else None


def accept_shortfall(actor: finance.Actor, reference: str, *, reason_kind: str, note: str) -> Shortfall:
    """D57: the booking is accepted as paid with less received than its total (discount, goodwill, negotiated channel rate).
    The difference is recorded with the reason, the booking counts as paid (issuance can go ahead), and the true received
    amount and profit stay as they are. Once per booking."""
    if reason_kind not in SHORTFALL_KINDS:
        raise Refused(422, "Choose the reason: discount, goodwill or negotiated channel rate.", "invalid_reason")
    if not (note or "").strip():
        raise Refused(422, "Explain the difference.", "note_required")
    with agencies.application_engine().begin() as connection:
        booking = _booking(connection, reference)
        if shortfall(booking["id"], connection):
            raise Refused(409, "A difference is already accepted on this booking.", "already_accepted")
        paid = connection.scalar(text("SELECT COALESCE(SUM(amount_minor), 0)::bigint FROM booking_payments WHERE booking_id = :b"), {"b": booking["id"]})
        difference = (booking["total_minor"] or 0) - paid
        if paid <= 0:
            raise Refused(409, "Record the payment received first.", "no_payment")
        if difference <= 0:
            raise Refused(409, "The payment already covers the total.", "nothing_short")
        connection.execute(text("INSERT INTO booking_payment_shortfalls (booking_id, amount_minor, reason_kind, note, recorded_by_user_id)"
                                " VALUES (:b, :a, :k, :n, :u)"),
                           {"b": booking["id"], "a": difference, "k": reason_kind, "n": note.strip(), "u": actor.user_id})
        connection.execute(text("UPDATE bookings SET payment_status = 'paid', updated_at = now(), revision = revision + 1 WHERE id = :b"), {"b": booking["id"]})
        from app.db.supplier_bookings import _event

        _event(connection, booking["id"], actor.user_id, "payment_shortfall_accepted",
               {"amount_minor": difference, "reason": SHORTFALL_KINDS[reason_kind], "note": note.strip(), "received_minor": paid})
        finance.audit(connection, actor, "payment_shortfall_accepted", "booking", booking["reference"], booking_id=booking["id"],
                      after={"amount_minor": difference, "received_minor": paid, "reason_kind": reason_kind}, reason=note.strip())
        return shortfall(booking["id"], connection)  # type: ignore[return-value]


# ============================================================================================ Booking: sold through
def set_sold_through(actor: finance.Actor, reference: str, value: str | None) -> str | None:
    cleaned = " ".join((value or "").split())[:160] or None
    with agencies.application_engine().begin() as connection:
        booking = _booking(connection, reference)
        before = connection.scalar(text("SELECT sold_through FROM bookings WHERE id = :b"), {"b": booking["id"]})
        connection.execute(text("UPDATE bookings SET sold_through = :v, updated_at = now(), revision = revision + 1 WHERE id = :b"),
                           {"v": cleaned, "b": booking["id"]})
        from app.db.supplier_bookings import _event

        _event(connection, booking["id"], actor.user_id, "sold_through_changed", {"before": before, "after": cleaned})
    return cleaned


# ================================================================================================== Customer Dues
@dataclass
class Due:
    kind: str  # booking | ticket_sale
    reference: str
    customer: str | None
    total_minor: int
    received_minor: int
    due_minor: int
    since: datetime
    payment_account: str | None


OPEN_BOOKING_STATUSES = ("held", "pending_payment", "payment_received", "confirmed", "ticket_issued", "paid_not_ticketed")


def _charged_sql(connection) -> str:
    """travelian#495: what booking b's customer owes in reissue, void and penalty charges (0 before migration 0074)."""
    if not servicing.available(connection):
        return "0::bigint"
    return ("COALESCE((SELECT SUM(v.passed_on_minor) FROM servicing_charges v WHERE v.booking_id = b.id AND v.payer = 'customer'), 0)::bigint")


def customer_dues() -> list[Due]:
    """Bookings and confirmed Ticket Sale Entries where less has been received than is due (less any accepted difference),
    with the reissue, void and penalty charges a customer owes (travelian#495), which a closed booking can owe too."""
    with agencies.application_engine().begin() as connection:
        charged_sql = _charged_sql(connection)
        rows = connection.execute(text(f"""
            SELECT * FROM (
              SELECT b.reference, COALESCE(NULLIF(TRIM(CONCAT(c.first_name, ' ', c.last_name)), ''), a.name) AS customer, b.total_minor,
                   COALESCE((SELECT SUM(p.amount_minor) FROM booking_payments p WHERE p.booking_id = b.id), 0)::bigint AS paid,
                   COALESCE((SELECT s.amount_minor FROM booking_payment_shortfalls s WHERE s.booking_id = b.id), 0)::bigint AS accepted,
                   COALESCE((SELECT SUM(r.amount_minor) FROM refunds r WHERE r.booking_id = b.id AND r.status = 'paid'), 0)::bigint AS refunded,
                   {charged_sql} AS charged, b.booking_status = ANY(:open) AS open, b.import_source IS NOT NULL AS imported, b.created_at,
                   (SELECT p.received_into FROM booking_payments p WHERE p.booking_id = b.id ORDER BY p.received_at DESC LIMIT 1) AS account
              FROM bookings b LEFT JOIN booking_customers c ON c.booking_id = b.id LEFT JOIN agencies a ON a.id = b.agency_id
              WHERE COALESCE(b.currency, 'PKR') = 'PKR' AND {not_test_sql()}
            ) h WHERE (open AND NOT imported) OR charged > 0"""), {"open": list(OPEN_BOOKING_STATUSES)}).mappings().all()
        sales = connection.execute(text("""
            SELECT t.id, t.number, t.state, t.passenger_name, a.name AS agency, t.sale_minor, t.received_minor, {moment} AS submitted_at, p.label AS account
            FROM ticket_sale_entries t LEFT JOIN agencies a ON a.id = t.agency_id LEFT JOIN payment_accounts p ON p.id = t.payment_account_id
            WHERE t.state IN ('confirmed', 'deleted')""".replace("{moment}", SALE_MOMENT))).mappings().all()
        charges = servicing.for_entries(connection, [t["id"] for t in sales])
        receipts = servicing.fee_receipts(connection, [t["id"] for t in sales if t["state"] == "deleted"])
    dues: list[Due] = []
    for r in rows:
        due = servicing.booking_due(total_minor=r["total_minor"] or 0, paid_minor=r["paid"], accepted_minor=r["accepted"], charged_minor=r["charged"],
                                    refunded_minor=r["refunded"], open_booking=r["open"], imported=r["imported"])
        if due > 0:
            # A closed or imported booking owes only the charges.
            total = (r["total_minor"] or 0) + r["charged"] if r["open"] and not r["imported"] else r["charged"]
            received = r["paid"] if r["open"] and not r["imported"] else r["charged"] - due
            dues.append(Due("booking", r["reference"], r["customer"], total, received, due, r["created_at"], r["account"] if r["paid"] else None))
    for t in sales:
        charged = servicing.charged_to_customer(charges.get(t["id"], []))
        voided = t["state"] == "deleted"  # its sale and what was received left the books; a charge to the customer stays owed
        paid, paid_into = receipts.get(t["id"], (0, None))
        total, received = (charged, paid) if voided else (t["sale_minor"] + charged, t["received_minor"])
        if received < total:
            dues.append(Due("ticket_sale", f"TSE-{t['number']}", t["agency"] and f"{t['passenger_name']} ({t['agency']})" or t["passenger_name"],
                            total, received, total - received, t["submitted_at"], (paid_into if voided else t["account"]) if received else None))
    return sorted(dues, key=lambda d: d.since)


# ================================================================================================ Pending tickets (travelian#496)
@dataclass
class PendingTicket:
    kind: str  # booking | ticket_sale
    reference: str
    customer: str | None
    pnr: str | None
    route: str | None
    on_hold: bool
    no_supplier_charge: bool
    due_minor: int
    total_minor: int
    since: datetime
    hold_until: datetime | None


def pending_tickets(now: datetime) -> list[PendingTicket]:
    """One list of flight and group tickets that are on hold, have no supplier charge, or are unpaid. Read only.

    Bookings: on hold = held / pending payment with the hold still running (a lapsed hold holds nothing and is left out); no
    supplier charge = ticketed with no supplier_charges row; unpaid = as Customer Dues (less any accepted difference).
    Test and imported bookings are left out. Ticket Sale Entries (saved ones): on hold by ticket status; no supplier charge =
    a balance deduction still waiting for Finance to confirm the entry; unpaid = less received than the sale price."""
    with agencies.application_engine().begin() as connection:
        charged_sql = _charged_sql(connection)
        rows = connection.execute(text("""
            SELECT b.reference, b.booking_status, b.hold_expires_at, b.created_at, b.total_minor,
                   """ + charged_sql + """ AS charged,
                   COALESCE(b.supplier_response ->> 'final_pnr', b.pnr) AS pnr,
                   COALESCE(NULLIF(TRIM(CONCAT(c.first_name, ' ', c.last_name)), ''), a.name) AS customer,
                   COALESCE((SELECT SUM(p.amount_minor) FROM booking_payments p WHERE p.booking_id = b.id), 0)::bigint AS paid,
                   COALESCE((SELECT s.amount_minor FROM booking_payment_shortfalls s WHERE s.booking_id = b.id), 0)::bigint AS accepted,
                   EXISTS (SELECT 1 FROM supplier_charges s WHERE s.booking_id = b.id
                          AND s.source NOT IN ('reissue', 'void', 'penalty')) AS has_charge
            FROM bookings b LEFT JOIN booking_customers c ON c.booking_id = b.id LEFT JOIN agencies a ON a.id = b.agency_id
            WHERE b.product IN ('flight', 'group') AND b.booking_status = ANY(:open) AND b.import_source IS NULL
              AND COALESCE(b.currency, 'PKR') = 'PKR'
              AND NOT (b.booking_status IN ('held', 'pending_payment') AND b.hold_expires_at IS NOT NULL AND b.hold_expires_at <= :now)"""
            f" AND {not_test_sql()}"),
            {"open": list(OPEN_BOOKING_STATUSES), "now": now}).mappings().all()
        sales = connection.execute(text("""
            SELECT t.id, t.number, t.passenger_name, a.name AS agency, t.pnr, t.route, t.ticket_status, t.state, t.supplier_id,
                   t.supplier_payment, t.sale_minor, t.received_minor, t.submitted_at, t.ticketing_deadline
            FROM ticket_sale_entries t LEFT JOIN agencies a ON a.id = t.agency_id
            WHERE t.state IN ('pending', 'confirmed')""")).mappings().all()
        charges = servicing.for_entries(connection, [t["id"] for t in sales])
    out: list[PendingTicket] = []
    for r in rows:
        item = PendingTicket(
            "booking", r["reference"], r["customer"], r["pnr"], None,
            on_hold=r["booking_status"] in ("held", "pending_payment"),
            no_supplier_charge=r["booking_status"] == "ticket_issued" and not r["has_charge"],
            due_minor=max((r["total_minor"] or 0) + r["charged"] - r["paid"] - r["accepted"], 0), total_minor=r["total_minor"] or 0,
            since=r["created_at"],
            hold_until=r["hold_expires_at"] if r["booking_status"] in ("held", "pending_payment") else None)
        out.append(item)
    for t in sales:
        out.append(PendingTicket(
            "ticket_sale", f"TSE-{t['number']}", t["agency"] and f"{t['passenger_name']} ({t['agency']})" or t["passenger_name"],
            t["pnr"], t["route"], on_hold=t["ticket_status"] == "on_hold",
            no_supplier_charge=(t["state"] == "pending" and bool(t["supplier_id"]) and t["ticket_status"] in MOVES_MONEY
                                and t["supplier_payment"] == "balance"),
            due_minor=max(t["sale_minor"] + servicing.charged_to_customer(charges.get(t["id"], [])) - t["received_minor"], 0),
            total_minor=t["sale_minor"], since=t["submitted_at"],
            hold_until=t["ticketing_deadline"] if t["ticket_status"] == "on_hold" else None))
    return sorted((i for i in out if i.on_hold or i.no_supplier_charge or i.due_minor), key=lambda i: i.since)


# ======================================================================================== Accounts (business / personal)
@dataclass
class AccountBalance:
    id: str
    label: str
    method: str
    bank_name: str | None
    account_title: str | None
    account_number: str | None
    iban: str | None
    ownership: str
    active: bool
    opening_minor: int
    booking_receipts_minor: int
    ticket_sale_receipts_minor: int
    top_ups_paid_minor: int
    #: Ticket Sale Entry supplier costs (migration 0053) and airline charges (0074) paid from it by bank transfer.
    supplier_payments_minor: int = 0
    #: Finance > Expenses paid from it, not voided (migration 0055).
    expenses_minor: int = 0
    #: Approved agency deposits paid into it (migration 0064, frontend issue 381).
    agency_deposits_minor: int = 0

    @property
    def sales_received_minor(self) -> int:
        return self.booking_receipts_minor + self.ticket_sale_receipts_minor

    @property
    def current_minor(self) -> int:
        return (self.opening_minor + self.sales_received_minor + self.agency_deposits_minor
                - self.top_ups_paid_minor - self.supplier_payments_minor - self.expenses_minor)


def account_balances(connection=None) -> list[AccountBalance]:
    """Sales received = bank-transfer / JazzCash booking payments recorded into the account + Ticket Sale Entry amounts
    received into it + approved agency deposits paid into it; supplier top-ups, Ticket Sale Entry supplier payments by bank
    transfer and expenses paid from it are taken out."""
    query = ("""
        SELECT a.id, a.label, a.method, a.bank_name, a.account_title, a.account_number, a.iban, a.ownership, a.active, a.opening_balance_minor,
          COALESCE((SELECT SUM(p.amount_minor) FROM booking_payments p WHERE p.account_id = a.id), 0)::bigint AS bookings,
          COALESCE((SELECT SUM(t.received_minor) FROM ticket_sale_entries t WHERE t.payment_account_id = a.id AND t.state = 'confirmed' AND NOT t.old_sale), 0)::bigint
          + {fee_receipts} AS sales,
          COALESCE((SELECT SUM(e.amount_minor) FROM supplier_wallet_entries e WHERE e.paid_from_account_id = a.id AND e.kind = 'top_up'), 0)::bigint AS top_ups,
          COALESCE((SELECT SUM(t.cost_minor) FROM ticket_sale_entries t WHERE t.supplier_paid_account_id = a.id AND t.state = 'confirmed'
                    AND t.supplier_payment = 'bank_transfer' AND t.ticket_status IN ('issued', 'awaiting_final_pnr') AND NOT t.old_sale), 0)::bigint
          + {charge_transfers} AS supplier_payments,
          COALESCE((SELECT SUM(x.amount_minor) FROM expenses x WHERE x.payment_account_id = a.id AND x.state = 'active'), 0)::bigint AS expenses,
          COALESCE((SELECT SUM(d.amount_minor) FROM agency_deposits d WHERE d.account_id = a.id AND d.status = 'approved'), 0)::bigint AS agency_deposits
        FROM payment_accounts a ORDER BY a.ownership, a.active DESC, a.label""")

    def read(conn):
        transfers = "0"
        if servicing.available(conn):  # travelian#495: airline charges transferred to a supplier's bank
            transfers = "COALESCE((SELECT SUM(v.amount_minor) FROM servicing_transfers v WHERE v.payment_account_id = a.id), 0)::bigint"
        fees = "0"
        if servicing.receipts_available(conn):  # travelian#495: fees on voided entries, paid by the customer
            fees = "COALESCE((SELECT SUM(f.amount_minor) FROM servicing_receipts f WHERE f.payment_account_id = a.id), 0)::bigint"
        sql = text(query.format(charge_transfers=transfers, fee_receipts=fees))
        return [AccountBalance(r["id"], r["label"], r["method"], r["bank_name"], r["account_title"], r["account_number"], r["iban"], r["ownership"],
                               r["active"], r["opening_balance_minor"], r["bookings"], r["sales"], r["top_ups"],
                               r["supplier_payments"], r["expenses"], r["agency_deposits"]) for r in conn.execute(sql).mappings().all()]
    if connection is not None:
        return read(connection)
    with agencies.application_engine().begin() as conn:
        return read(conn)


@dataclass
class CashReceipt:
    number: int
    at: datetime
    customer: str
    amount_minor: int
    note: str | None


def cash_receipts(limit: int = 500) -> list[CashReceipt]:
    """Travelian's cash ledger (travelian#546): the confirmed Ticket Sale Entry amounts received in cash, newest first.
    A voided or reversed entry is not listed, as it is in no balance."""
    with agencies.application_engine().begin() as connection:
        rows = connection.execute(text(
            f"SELECT t.number, {SALE_MOMENT} AS at,"
            " t.passenger_name, t.received_minor, t.cash_note FROM ticket_sale_entries t JOIN payment_accounts a ON a.id = t.payment_account_id"
            " WHERE a.method = 'cash' AND t.state = 'confirmed' AND t.received_minor > 0 AND NOT t.old_sale ORDER BY at DESC, t.number DESC LIMIT :l"),
            {"l": limit}).all()
    return [CashReceipt(*r) for r in rows]


def update_account(actor: finance.Actor, account_id: str, *, ownership: str | None, opening_balance_minor: int | None) -> None:
    with agencies.application_engine().begin() as connection:
        before = connection.execute(text("SELECT ownership, opening_balance_minor FROM payment_accounts WHERE id = :a FOR UPDATE"),
                                    {"a": account_id}).mappings().one_or_none()
        if before is None:
            raise Refused(404, "Account not found.", "not_found")
        if ownership is not None and ownership not in ("business", "personal"):
            raise Refused(422, "Choose business or personal.", "invalid_ownership")
        changes = {k: v for k, v in (("ownership", ownership), ("opening_balance_minor", opening_balance_minor)) if v is not None}
        for key, value in changes.items():
            connection.execute(text(f"UPDATE payment_accounts SET {key} = :v WHERE id = :a"), {"v": value, "a": account_id})
        finance.audit(connection, actor, "account_updated", "payment_account", account_id, before=dict(before), after=changes)


# ==================================================================================================== Overview
@dataclass
class Activity:
    at: datetime
    kind: str  # top_up | ticket_sale
    title: str
    amount_minor: int
    supplier_name: str | None
    by_role: str | None
    link: str | None


def activity(*, start: datetime | None, end: datetime | None, supplier_id: str | None, limit: int = 20) -> list[Activity]:
    with agencies.application_engine().begin() as connection:
        rows = connection.execute(text("""
            SELECT * FROM (
              SELECT e.recorded_at AS at, 'top_up' AS kind, e.amount_minor AS amount, s.name AS supplier, e.provider_id AS supplier_id,
                     e.recorded_by_user_id AS by_user, e.reference AS ref, NULL::bigint AS number, NULL::text AS state
              FROM supplier_wallet_entries e LEFT JOIN suppliers s ON s.id = e.provider_id WHERE e.kind = 'top_up'
              UNION ALL
              SELECT {moment}, 'ticket_sale', t.sale_minor, s.name, t.supplier_id, t.submitted_by_user_id, t.pnr, t.number, t.state
              FROM ticket_sale_entries t LEFT JOIN suppliers s ON s.id = t.supplier_id WHERE t.state NOT IN ('rejected', 'reversed', 'deleted')
            ) h WHERE (CAST(:start AS timestamptz) IS NULL OR at >= :start) AND (CAST(:end AS timestamptz) IS NULL OR at < :end)
                  AND (CAST(:sup AS text) IS NULL OR supplier_id = :sup)
            ORDER BY at DESC LIMIT :l""".replace("{moment}", SALE_MOMENT)), {"start": start, "end": end, "sup": supplier_id, "l": limit}).mappings().all()
        roles = ledger._roles(connection, {r["by_user"] for r in rows if r["by_user"]})
    out = []
    for r in rows:
        if r["kind"] == "top_up":
            title = f"Top-up to {r['supplier'] or 'a supplier'}" + (f" (ref {r['ref']})" if r["ref"] else "")
            link = "/admin/finance/supplier-balances"
        else:
            title = f"Ticket Sale Entry #{r['number']}" + (" waiting for Finance" if r["state"] == "pending" else "") + (f" · {r['supplier']}" if r["supplier"] else "")
            link = "/admin/finance/ticket-sales"
        out.append(Activity(r["at"], r["kind"], title, r["amount"], r["supplier"], roles.get(r["by_user"]) if r["by_user"] else None, link))
    return out


def sales_profit(start: datetime | None, end: datetime | None) -> tuple[int, int]:
    """(Ticket Sale Entry profit, count) of confirmed entries issued in the range (travelian#317: Issued on, else Booked on)."""
    with agencies.application_engine().begin() as connection:
        row = connection.execute(text(("SELECT COALESCE(SUM(sale_minor - cost_minor), 0)::bigint, COUNT(*), array_agg(id) FROM ticket_sale_entries"
                                      " WHERE state = 'confirmed'"
                                      " AND (CAST(:s AS timestamptz) IS NULL OR {m} >= :s)"
                                      " AND (CAST(:e AS timestamptz) IS NULL OR {m} < :e)").replace("{m}", SALE_MOMENT_BARE)),
                                 {"s": start, "e": end}).one()
        # travelian#495: less the reissue, void and penalty charges on those entries that nobody else pays.
        # A voided entry's sale is gone but its charges stay.
        voided = connection.scalars(text(("SELECT id FROM ticket_sale_entries WHERE state = 'deleted'"
                                         " AND (CAST(:s AS timestamptz) IS NULL OR {m} >= :s)"
                                         " AND (CAST(:e AS timestamptz) IS NULL OR {m} < :e)").replace("{m}", SALE_MOMENT_BARE)),
                                    {"s": start, "e": end}).all()
        borne = sum(servicing.borne_by_travelian(found)
                    for found in servicing.for_entries(connection, list(row[2] or []) + list(voided)).values())
    return row[0] - borne, row[1]


def pending_sales_count() -> int:
    with agencies.application_engine().begin() as connection:
        return int(connection.scalar(text("SELECT COUNT(*) FROM ticket_sale_entries WHERE state = 'pending'")) or 0)


def today_pkt() -> date:
    return (datetime.now(timezone.utc) + timedelta(hours=5)).date()




# ============================================================================================ Booking detail extras
@dataclass
class BookingExtras:
    sold_through: str | None
    shortfall: Shortfall | None
    billing: Billing | None
    refund_credits: list[SupplierRefund]
    suppliers: list[tuple[str, str]]
    paid_minor: int


def booking_extras(reference: str) -> BookingExtras | None:
    """What migration 0037 adds to the booking detail. None before it is applied."""
    from app.db import online_attempts

    with agencies.application_engine().begin() as connection:
        if not online_attempts.has_finance_ops(connection):
            return None
        row = connection.execute(text("SELECT id, provider_id, sold_through FROM bookings WHERE reference = :r"), {"r": reference}).mappings().one_or_none()
        if row is None or row["provider_id"] == TEST_PROVIDER:
            return None
        found = billing(row["id"], connection)
        supplier_id = (found.supplier_id if found else None) or _default_supplier(connection, row["provider_id"])
        credits = [_refund(r) for r in connection.execute(text(_REFUND_SELECT + " WHERE r.supplier_id = :s AND r.status = ANY(:open) ORDER BY r.opened_on"),
                                                          {"s": supplier_id, "open": list(REFUND_OPEN)}).mappings().all()] if supplier_id else []
        paid = int(connection.scalar(text("SELECT COALESCE(SUM(amount_minor), 0) FROM booking_payments WHERE booking_id = :b"), {"b": row["id"]}) or 0)
        return BookingExtras(row["sold_through"], shortfall(row["id"], connection), found, [c for c in credits if c.remaining_minor > 0],
                             [(s.id, s.name) for s in ledger.suppliers(connection)], paid)


# ================================================================================================ Ticketing deadlines (#317)
@dataclass
class DueDeadline:
    sale_id: str
    number: int
    passenger_name: str
    route: str | None
    pnr: str | None
    deadline: datetime


def claim_due_deadlines(now: datetime, within: timedelta) -> list[DueDeadline]:
    """On-hold tickets (confirmed or waiting for Finance) whose ticketing deadline is within `within` and that haven't been
    alerted for this deadline: marked alerted and returned, so each deadline is alerted once even with several processes.
    Changing the deadline clears the mark (the in-place correction)."""
    with agencies.application_engine().begin() as connection:
        rows = connection.execute(text("""
            UPDATE ticket_sale_entries SET deadline_alerted_at = :now WHERE id IN (
              SELECT id FROM ticket_sale_entries WHERE state IN ('confirmed', 'pending') AND ticket_status = 'on_hold'
                AND ticketing_deadline IS NOT NULL AND deadline_alerted_at IS NULL AND ticketing_deadline <= :until
              ORDER BY ticketing_deadline FOR UPDATE SKIP LOCKED)
            RETURNING id, number, passenger_name, route, pnr, ticketing_deadline"""), {"now": now, "until": now + within}).mappings().all()
    return sorted((DueDeadline(r["id"], r["number"], r["passenger_name"], r["route"], r["pnr"], r["ticketing_deadline"]) for r in rows),
                  key=lambda d: d.deadline)


# ============================================================================================ Dashboard and Reports (issue 320)
#: How an entry's ticket status reads as a booking status: issued is a ticket; awaiting the final PNR is a paid-for sale whose
#: ticket isn't out yet (not counted as issued); on hold is a hold until its ticketing deadline.
_AS_BOOKING_STATUS = {"issued": "ticket_issued", "awaiting_final_pnr": "payment_received", "on_hold": "held"}


def dashboard_rows(submitted_by: str | None = None):
    """submitted_by: staff without Finance see only the entries they submitted, as on Ticket Sale Entry.
    Ticket Sale Entries as dashboard / Finance Reports rows ("TSE-N"): saved ones (pending or confirmed); rejected, corrected
    (reversed: the correction is its own entry) and deleted ones are left out, so nothing is counted twice. Dated by Issued on,
    else Booked on (travelian#317). Group Supplier entries are Group, the others Flights. [] before the table exists."""
    from app.db.bookings import BookingRow

    with agencies.application_engine().begin() as connection:
        if not connection.scalar(text("SELECT to_regclass('ticket_sale_entries') IS NOT NULL")):
            return []
        rows = connection.execute(text(
            "SELECT t.number, t.pnr, s.section, t.ticket_status, t.sale_minor, t.cost_minor, t.received_minor, t.agency_id,"
            " a.name AS agency_name, t.passenger_name, t.ticketing_deadline, t.submitted_at,"
            " t.airline, t.route, t.travel_date, t.return_date, t.submitted_by_user_id, NULLIF(TRIM(u.display_name), '') AS submitter_name,"
            " u.email AS submitter_email,"
            f" {SALE_MOMENT} AS at"
            " FROM ticket_sale_entries t LEFT JOIN suppliers s ON s.id = t.supplier_id LEFT JOIN agencies a ON a.id = t.agency_id"
            " LEFT JOIN users u ON u.id = t.submitted_by_user_id"
            " WHERE t.state IN ('pending', 'confirmed') AND (CAST(:u AS text) IS NULL OR t.submitted_by_user_id::text = :u)"),
            {"u": submitted_by}).mappings().all()
    out = []
    for row in rows:
        received, sale = row["received_minor"] or 0, row["sale_minor"] or 0
        out.append(BookingRow(
            booking_id=f"TSE-{row['number']}", pnr=row["pnr"], product="group" if SOURCE_TYPES.get(row["section"]) == "group_supplier" else "flight",
            provider=None, status=_AS_BOOKING_STATUS.get(row["ticket_status"], "held"),
            payment_status="paid" if received >= sale else ("partly_paid" if received else "unpaid"),
            ticket_status="issued" if row["ticket_status"] == "issued" else None, created_at=row["at"],
            hold_expires_at=row["ticketing_deadline"] if row["ticket_status"] == "on_hold" else None, currency="PKR",
            total_minor=sale, supplier_cost_minor=row["cost_minor"], agency_id=row["agency_id"], agency_name=row["agency_name"],
            updated_at=row["submitted_at"], customer_name=row["passenger_name"], ticket_sale_received_minor=received,
            created_by_user_id=row["submitted_by_user_id"], created_by_name=row["submitter_name"], created_by_email=row["submitter_email"],
            sale_airline=row["airline"], sale_route=row["route"], sale_travel_date=row["travel_date"], sale_return=row["return_date"] is not None,
            source_type="own_airline_id" if row["section"] == "direct" else ("supplier" if row["section"] in SOURCE_TYPES else None),
        ))
    return out
