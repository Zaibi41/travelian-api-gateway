"""Admin Bookings list and Booking detail, computed server-side.

Field visibility (spec v3.0 D23) is applied while building the response:
supplier names (`provider`, provider filter options) and cost/margin
(`fare.supplier_cost`, `fare.margin`, `supplier_payment`) are never set for a
viewer without the matching permission, so they are absent from the JSON.
"""

from __future__ import annotations

import re
from calendar import monthrange
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from datetime import date, datetime, timedelta

from app.core import pii
from app.core.field_visibility import FieldVisibility
from app.db.booking_owners import Owner
from app.db.booking_people import People
from app.db.bookings import BookingRow
from app.services.admin_dashboard import (
    CLOSED, DASHBOARD_PRODUCTS, OPEN_HOLD, agency_options, attention_kind, channel_of, expires_within, is_unknown_issuance, period_range,
)
from app.services import baggage, group_terms
from app.services.group_ticketing_status import ticketing_status
from app.services.pricing import cost_unknown
from app.schemas.booking_common import BookingOwnerView
from app.schemas.admin_bookings import (
    CustomerEmailProblem,
    BookingAuditEntry, BookingCustomer, BookingDetail, BookingPayment, BookingFare, BookingList, BookingListCards, BookingListFilterOptions,
    BookingListItem, BookingMoney, BookingPassenger, BookingSegment, BookingStatuses, FarePerPassenger, FilterOption, SupplierPayment,
)

#: Bookings tabs. "group" has no rows in the bookings table yet, but the tab exists.
BOOKING_PRODUCTS = {**DASHBOARD_PRODUCTS, "group": "Group Ticketing"}

#: Detail tabs whose data is not recorded in the gateway yet.
SECTIONS_NOT_AVAILABLE = ["itinerary", "passengers", "payments", "tickets", "servicing", "audit"]


@dataclass(frozen=True)
class BookingListQuery:
    product: str | None = None
    period: str = "all"
    date_type: str = "created"
    q: str | None = None  # lower-case
    booking_status: str | None = None
    payment_status: str | None = None
    issuance_status: str | None = None
    provider: str | None = None  # lower-case; only when the viewer may see supplier names
    agency: str | None = None  # agency id
    card: str | None = None  # a card's own rule, see CARD_RULES
    # gateway#91, back office only:
    channel: str | None = None  # "b2c" or "b2b"
    created_by: str | None = None  # user id
    airline: str | None = None  # lower-case airline name or IATA code
    route: str | None = None  # lower-case route, as in the filter options
    trip_type: str | None = None
    ttl: str | None = None
    issued_by: str | None = None  # user id of a ticket's issuer
    # gateway#92, back office only:
    supplier_status: str | None = None
    source_type: str | None = None  # only when the viewer may see supplier names
    limit: int = 50
    offset: int = 0


# Southair holds were stored with this source while Southair ran on its test host; they are real bookings, not imports.
SOUTHAIR_HOLD_SOURCE = "southair_uat"


def is_sample(booking: BookingRow) -> bool:
    """A row from a one-time import (labelled "Imported" for staff). Southair holds are ordinary bookings (issue #79)."""
    return booking.import_source is not None and booking.import_source != SOUTHAIR_HOLD_SOURCE


def payment_status(booking: BookingRow) -> str:
    return booking.payment_status if booking.payment_status in ("paid", "part_paid") else "unpaid"


def issuance_status(booking: BookingRow) -> str:
    if booking.ticket_status in ("unknown", "requested", "processing"):
        return booking.ticket_status
    return "issued" if booking.ticket_status == "issued" or booking.status == "ticket_issued" else "not_issued"


def data_label(booking: BookingRow) -> str | None:
    return "Imported" if is_sample(booking) else None


def customer_or_agency(booking: BookingRow) -> str | None:
    """Agency name for agency bookings, otherwise the saved customer's name."""
    return booking.agency_name or booking.customer_name


def _add_profit(fare, booking) -> None:
    """The finance profit breakdown (travelian#70), the same calculation as Finance > Reports and the dashboard."""
    from fastapi import HTTPException
    from sqlalchemy.exc import SQLAlchemyError

    from app.schemas.finance import ProfitView
    from app.services import finance_reports

    try:
        profit = finance_reports.profits([booking])[booking.booking_id]
    except (HTTPException, SQLAlchemyError):  # supplementary: the booking still opens without it
        return
    currency = (booking.currency or "PKR").upper()
    fare.profit = ProfitView(
        selling=_money(profit.selling_minor, currency), fees_charged=_money(profit.fees_charged_minor, currency),
        supplier_charge=None if profit.supplier_charge_minor is None else _money(profit.supplier_charge_minor, currency),
        servicing=_money(profit.servicing_minor, currency) if profit.servicing_minor else None,
        recharged=_money(profit.recharged_minor, currency) if profit.recharged_minor else None,
        supplier_charge_basis=profit.supplier_charge_basis, payment_fees=_money(profit.payment_fees_minor, currency),
        refunds=_money(profit.refunds_minor, currency), profit=None if profit.profit_minor is None else _money(profit.profit_minor, currency),
        shortfall=_money(profit.shortfall_minor, currency) if profit.shortfall_minor else None, missing=list(profit.missing))


def _add_slips(detail, reference: str) -> None:
    """The customer's chosen account and payment slips (travelian#76, gateway#56)."""
    from app.db import payment_accounts, payment_slips
    from app.schemas.admin_bookings import BookingSlip

    from fastapi import HTTPException
    from sqlalchemy.exc import SQLAlchemyError

    try:
        chosen = payment_slips.chosen_account(reference)
        slips = payment_slips.for_booking(reference)
    except (HTTPException, SQLAlchemyError):  # supplementary: the booking still opens without them
        return
    if chosen:
        detail.chosen_account = next((a.label for a in payment_accounts.list_accounts(True) if a.id == chosen), None)
    if slips:
        detail.payment_slips = [BookingSlip(id=s.id, method=s.method, account_label=s.account_label, amount=_money(s.amount_minor, s.currency),
                                            payer_reference=s.payer_reference, content_type=s.content_type, status=s.status,
                                            submitted_at=s.submitted_at, rejection_reason=s.rejection_reason) for s in slips]


def _money(amount: int | None, currency: str | None) -> BookingMoney:
    return BookingMoney(amount_minor=amount or 0, currency=(currency or "PKR").upper())


PAID_PENDING = "paid_issuance_pending"
PAID_NEEDS_STAFF = (PAID_PENDING, "paid_not_ticketed")


def booking_status(booking: BookingRow) -> str:
    """The booking status staff see. A flight with an open hold, fully paid and not ticketed is "Paid, issuance pending"
    (derived, never stored: the stored status stays 'held', so issuing works as before)."""
    if (booking.product == "flight" and booking.status in OPEN_HOLD and payment_status(booking) == "paid"
            and issuance_status(booking) in ("not_issued", "requested", "unknown")):
        return PAID_PENDING
    return booking.status


def _statuses(booking: BookingRow) -> BookingStatuses:
    return BookingStatuses(booking=booking_status(booking), payment=payment_status(booking), issuance=issuance_status(booking))


#: A Ticket Sale Entry's route is typed by staff: airport codes are shown as every other route is.
_CODE_ROUTE = re.compile(r"\s*[A-Za-z]{3}(?:\s*(?:-|–|—|→|/|>)\s*[A-Za-z]{3})+\s*")


@dataclass(frozen=True)
class Trip:
    """What the flight filters and columns read (gateway#91). Unknown parts are None (no flights recorded)."""

    airline_code: str | None = None
    airline_name: str | None = None
    route: str | None = None
    travel_date: date | None = None
    trip_type: str | None = None


def _day(value) -> date | None:
    try:
        return date.fromisoformat(str(value or "")[:10])
    except ValueError:
        return None


def trip_of(booking: BookingRow) -> Trip:
    if booking.is_ticket_sale:
        route = (booking.sale_route or "").strip()
        if _CODE_ROUTE.fullmatch(route):
            route = " → ".join(code.upper() for code in re.findall("[A-Za-z]{3}", route))
        return Trip(airline_name=(booking.sale_airline or "").strip() or None, route=route or None,
                    travel_date=booking.sale_travel_date, trip_type="return" if booking.sale_return else "one_way")
    legs = [leg for leg in booking.itinerary or [] if isinstance(leg, dict)]
    if not legs:
        return Trip()
    airline = airline_of(legs)
    # "leg" numbers the flights of a multi-city trip; one way and round trip have only "direction".
    trip_type = "multi_city" if any(leg.get("leg") for leg in legs) else (
        "return" if any(leg.get("direction") == "return" for leg in legs) else "one_way")
    return Trip(airline_code=airline.get("airline_code"), airline_name=airline.get("airline_name"), route=route_of(legs),
                travel_date=_day(legs[0].get("departure_local")), trip_type=trip_type)


def ttl_bucket(booking: BookingRow, now: datetime) -> str | None:
    """Time left on the hold. None when there is no hold: ticketed, confirmed, paid with the airline pending, cancelled."""
    if booking.status == "expired":
        return "expired"
    if booking.status not in OPEN_HOLD or issuance_status(booking) == "issued":
        return None
    if booking.hold_expires_at is None:
        return "no_limit"
    left = booking.hold_expires_at - now
    if left <= timedelta(0):
        return "expired"
    if left < timedelta(hours=2):
        return "under_2h"
    return "2h_to_24h" if left <= timedelta(hours=24) else "over_24h"


def supplier_status(booking: BookingRow, now: datetime, window_hours: int) -> str | None:
    """What the airline or supplier says (gateway#92, spec 19.1), from what is recorded. None: nothing known (hotels and
    others, Ticket Sale Entries, imports, no PNR, or closed by Travelian without the supplier saying so). "pnr_active" and
    "schedule_changed" are never returned: nothing records them yet. "Time limit near" is the Expiring soon rule."""
    if booking.product not in ("flight", "group") or booking.is_ticket_sale or is_sample(booking):
        return None
    if booking.supplier_cancelled:
        return "supplier_cancelled"
    if not booking.pnr or booking.status in CLOSED:
        return None
    if issuance_status(booking) != "issued" and expires_within(booking, now, timedelta(hours=window_hours)):
        return "time_limit_near"
    return "pnr_created"


def _in_dates(booking: BookingRow, query: BookingListQuery, now: datetime) -> bool:
    bounds = period_range(query.period, now)
    if bounds is None:
        return True
    if query.date_type == "travel":  # whole days: a flight later today is "today"
        start, end, exclusive = bounds
        day = trip_of(booking).travel_date
        last = (end - timedelta(microseconds=1) if exclusive else end).date()
        # Trips still to come count in the month or year they fly in, not only up to today.
        if query.period == "this-month":
            last = start.date().replace(day=monthrange(start.year, start.month)[1])
        elif query.period == "this-year":
            last = start.date().replace(month=12, day=31)
        return day is not None and start.date() <= day <= last
    value = booking.created_at
    if value is None:
        return False
    start, end, exclusive = bounds
    return start <= value and (value < end if exclusive else value <= end)


def visible_pnr(booking: BookingRow, visibility: FieldVisibility) -> str | None:
    """A group booking's PNR is the supplier's PNR: only with the supplier names permission."""
    return booking.pnr if booking.product != "group" or visibility.supplier_names else None


def _matches_text(booking: BookingRow, q: str, visibility: FieldVisibility) -> bool:
    # Booking ID and PNR; ticket numbers, passenger names and phones are searched in the database (db/ticket_records.py).
    return any(q in (value or "").lower() for value in (booking.booking_id, visible_pnr(booking, visibility)))


def visible_to(booking: BookingRow, visibility: FieldVisibility) -> bool:
    """A supplier hold Travelian couldn't record ('hold_unrecorded') only reaches viewers with supplier access."""
    return booking.status != "hold_unrecorded" or visibility.supplier_names


def _in_tab(bookings: Iterable[BookingRow], product: str | None, visibility: FieldVisibility) -> list[BookingRow]:
    return [b for b in bookings if b.product in BOOKING_PRODUCTS and (product is None or b.product == product) and visible_to(b, visibility)]


def _filtered(bookings: list[BookingRow], query: BookingListQuery, now: datetime, visibility: FieldVisibility,
              window_hours: int, tickets: Mapping[str, list] | None = None,
              matched: frozenset[str] | set[str] = frozenset()) -> list[BookingRow]:
    return [
        b for b in bookings
        if _in_dates(b, query, now)
        and (query.q is None or _matches_text(b, query.q, visibility) or b.booking_id in matched)
        and (query.issued_by is None or any(t.issued_by_user_id == query.issued_by for t in (tickets or {}).get(b.booking_id, ())))
        and (query.booking_status is None or booking_status(b) == query.booking_status)
        and (query.payment_status is None or payment_status(b) == query.payment_status)
        and (query.issuance_status is None or issuance_status(b) == query.issuance_status)
        and (query.provider is None or (b.provider or "").lower() == query.provider)
        and (query.agency is None or b.agency_id == query.agency)
        and (query.channel is None or channel_of(b) == query.channel)
        and (query.created_by is None or b.created_by_user_id == query.created_by)
        and (query.ttl is None or ttl_bucket(b, now) == query.ttl)
        and (query.supplier_status is None or supplier_status(b, now, window_hours) == query.supplier_status)
        and (query.source_type is None or b.source_type == query.source_type)
        and _matches_trip(b, query)
    ]


def _matches_trip(booking: BookingRow, query: BookingListQuery) -> bool:
    if query.airline is None and query.route is None and query.trip_type is None:
        return True
    trip = trip_of(booking)
    return ((query.airline is None or query.airline in ((trip.airline_name or "").lower(), (trip.airline_code or "").lower()))
            and (query.route is None or (trip.route or "").lower() == query.route)
            and (query.trip_type is None or trip.trip_type == query.trip_type))


def _creator(booking: BookingRow) -> str | None:
    return booking.created_by_name or booking.created_by_email


def _open_hold(booking: BookingRow, now: datetime) -> bool:
    """Active hold with a deadline (spec 7: On Hold)."""
    return booking.status in OPEN_HOLD and booking.hold_expires_at is not None and booking.hold_expires_at > now


def _needs_work(booking: BookingRow, now: datetime) -> bool:
    """False for a cancelled or expired booking. A hold past its deadline is expired even before it is marked so, unless
    money was taken or a ticket was asked for: someone still has to act on that."""
    if booking.status in CLOSED:
        return False
    return not (ttl_bucket(booking, now) == "expired" and payment_status(booking) == "unpaid" and issuance_status(booking) == "not_issued")


def owner_view(owners: dict[str, Owner] | None, reference: str) -> BookingOwnerView | None:
    owner = (owners or {}).get(reference)
    return BookingOwnerView(user_id=owner.user_id, name=owner.name) if owner else None


def card_rules(now: datetime, window_hours: int, owners: dict[str, Owner] | None = None,
               tickets: Mapping[str, list] | None = None):
    """Each card's rule. A card counts, and its filter lists, exactly these rows."""
    window = timedelta(hours=window_hours)
    return {
        "confirmed": lambda b: b.status == "confirmed",
        "on_hold": lambda b: _open_hold(b, now),
        "cancelled": lambda b: b.status in CLOSED,  # cancelled or expired
        "unpaid": lambda b: payment_status(b) != "paid" and b.status not in CLOSED,  # part-paid still owes money
        "expiring_soon": lambda b: expires_within(b, now, window),
        # The dashboard's needs-action cards open these: the same classification, so the numbers agree.
        "awaiting_issuance": lambda b: attention_kind(b, now, window) == "pending_issuance",
        "hold_deadlines": lambda b: _open_hold(b, now),
        "payment_pending": lambda b: attention_kind(b, now, window) == "payment_pending",
        "paid_not_issued": lambda b: booking_status(b) in PAID_NEEDS_STAFF,
        # gateway#85: the dashboard's Unknown issuance card opens this (the same rule: flights with an unknown issuing outcome).
        "unknown_issuance": lambda b: is_unknown_issuance(b),
        # gateway#88: back office only (the agency route passes no owners and doesn't offer this card).
        "unassigned": lambda b: owners is not None and not b.is_ticket_sale and b.booking_id not in owners and _needs_work(b, now),
        # gateway#94: a ticket issued today (the dashboard's day, Pakistan time).
        "issued_today": lambda b: any(t.issued_at is not None and t.issued_at.astimezone(now.tzinfo).date() == now.date()
                                      for t in (tickets or {}).get(b.booking_id, ())),
    }


def build_cards(rows: list[BookingRow], product: str | None, now: datetime, window_hours: int,
                owners: dict[str, Owner] | None = None, tickets: Mapping[str, list] | None = None,
                issue_records: bool = True) -> BookingListCards:
    """Counts over the rows in the current filters (spec 7: "total records in the filter")."""
    rules = card_rules(now, window_hours, owners, tickets)
    count = lambda name: sum(rules[name](b) for b in rows)  # noqa: E731
    cards = BookingListCards(
        all_bookings=len(rows), confirmed=count("confirmed"), on_hold=count("on_hold"), cancelled=count("cancelled"),
        unpaid=count("unpaid"), expiring_soon=count("expiring_soon"), expiring_window_hours=window_hours,
        payment_pending=count("payment_pending"),  # every tab: the dashboard counts every product (travelian#368)
    )
    if owners is not None:
        cards.unassigned = count("unassigned")
    if tickets is not None and issue_records:
        cards.issued_today = count("issued_today")
    if product in ("flight", "group"):
        cards.hold_deadlines = count("hold_deadlines")
    # All Bookings and Group Ticketing too: the dashboard's Pending issuance opens them (gateway#96).
    if product in (None, "flight", "group"):
        cards.awaiting_issuance = count("awaiting_issuance")
    if product == "flight":
        cards.paid_not_issued = count("paid_not_issued")
        cards.unknown_issuance = count("unknown_issuance")
    return cards


def _sort_key(booking: BookingRow) -> float:
    return -(booking.created_at.timestamp() if booking.created_at else float("-inf"))


def _text_options(values: Iterable[str | None]) -> list[FilterOption]:
    """One option per value, ignoring case."""
    found: dict[str, str] = {}
    for value in sorted(v for v in values if v):
        found.setdefault(value.lower(), value)
    return [FilterOption(value=key, label=found[key]) for key in sorted(found)]


def build_list(
    bookings: Iterable[BookingRow], query: BookingListQuery, now: datetime, window_hours: int, visibility: FieldVisibility,
    back_office: bool = False, can_issue_tickets: bool = False, owners: dict[str, Owner] | None = None,
    tickets: Mapping[str, list] | None = None, matched: frozenset[str] | set[str] = frozenset(), issue_records: bool = True,
) -> BookingList:
    """back_office: also the channel, creator, flight, TTL and group columns, actions and filter options (never on the
    agency portal). can_issue_tickets: the viewer has that permission (a group booking's Confirm).
    owners (gateway#88): back office only; None leaves out the owner and the Unassigned count.
    tickets (gateway#94): each booking's tickets (db/ticket_records.py), back office only; matched: references the search
    found there; issue_records: False until issue time and issuer are recorded (migration 0087)."""
    bookings = list(bookings)
    tab = _in_tab(bookings, query.product, visibility)
    # Cards follow every filter except the card itself, so picking a card doesn't zero the others.
    in_filters = _filtered(tab, query, now, visibility, window_hours, tickets, matched)
    card_rule = card_rules(now, window_hours, owners, tickets).get(query.card) if query.card else None
    # travelian#380: test bookings are listed, but no card counts them (and so a card's list doesn't show them).
    counted = [b for b in in_filters if not b.is_test]
    rows = sorted(in_filters if card_rule is None else [b for b in counted if card_rule(b)], key=_sort_key)
    page = rows[query.offset:query.offset + query.limit]

    options = BookingListFilterOptions(agencies=agency_options(tab))
    if back_office:
        creators = {b.created_by_user_id: _creator(b) or b.created_by_user_id for b in tab if b.created_by_user_id}
        options.created_by = [FilterOption(value=v, label=l) for v, l in sorted(creators.items(), key=lambda c: c[1].lower())]
        trips = [trip_of(b) for b in tab]
        options.airlines = _text_options(t.airline_name or t.airline_code for t in trips)
        options.routes = _text_options(t.route for t in trips)
    if visibility.supplier_names:
        names = {(b.provider or "").strip() for b in tab} - {""}
        options.providers = [FilterOption(value=n.lower(), label=n) for n in sorted(names, key=str.lower)]

    if tickets is not None and issue_records:
        issuers = {(t.issued_by_user_id, t.issued_by or t.issued_by_user_id)
                   for b in tab for t in tickets.get(b.booking_id, ()) if t.issued_by_user_id}
        options.issuers = [FilterOption(value=v, label=l) for v, l in sorted(issuers, key=lambda i: i[1].lower())]

    cards = build_cards(counted, query.product, now, window_hours, owners, tickets, issue_records)
    cards.test_bookings = (len(in_filters) - len(counted)) or None  # travelian#469: the page says they aren't counted
    items = []
    for b in page:
        item = BookingListItem(
            booking_id=b.booking_id, pnr=visible_pnr(b, visibility), product=b.product, customer_or_agency=customer_or_agency(b), test=b.is_test or None,
            statuses=_statuses(b), amount=_money(b.total_minor, b.currency),
            created_at=b.created_at, expires_at=b.hold_expires_at, sample=is_sample(b), data_label=data_label(b),
            **airline_of(b.itinerary),
        )
        if visibility.supplier_names and b.provider:
            item.provider = b.provider
        if back_office:
            trip = trip_of(b)
            item.channel, item.created_by_user_id, item.created_by_name = channel_of(b), b.created_by_user_id, _creator(b)
            item.airline_name = item.airline_name or trip.airline_name
            item.route, item.travel_date, item.trip_type, item.ttl = trip.route, trip.travel_date, trip.trip_type, ttl_bucket(b, now)
            if b.product == "group":
                _add_group(item, b, can_issue_tickets)
            item.supplier_status = supplier_status(b, now, window_hours)
            if visibility.supplier_names:
                item.source_type = b.source_type
        item.owner = owner_view(owners, b.booking_id)
        item.ticket_numbers = [t.number for t in (tickets or {}).get(b.booking_id, ()) if t.number] or None
        items.append(item)

    return BookingList(
        contains_sample_data=any(is_sample(b) for b in bookings),
        cards=cards,
        filter_options=options, total=len(rows), limit=query.limit, offset=query.offset, items=items,
    )


def _add_group(item: BookingListItem, booking: BookingRow, can_issue_tickets: bool) -> None:
    """The Group Ticketing columns and actions (gateway#96)."""
    from app.services import group_holds  # late: group_holds imports this module's helpers

    first = next((leg for leg in booking.itinerary or [] if isinstance(leg, dict)), {})
    item.departure_local = first.get("departure_local") or None
    item.seats = booking.seats
    item.can_release = group_holds.releasable_from_list(booking)
    # Confirm = record the airline's final PNR (POST .../tickets), which makes a paid hold "confirmed".
    item.can_confirm = (can_issue_tickets and not booking.is_ticket_sale and booking.status == "held"
                        and payment_status(booking) == "paid" and not booking.final_pnr
                        and issuance_status(booking) == "not_issued")


def route_of(itinerary: list[dict] | None) -> str | None:
    """"LHE → DXB → LHE": the airports in travel order, a connection's airport once."""
    if not itinerary:
        return None
    airports: list[str] = []
    for segment in itinerary:
        for code in (segment.get("origin"), segment.get("destination")):
            if code and (not airports or airports[-1] != code):
                airports.append(code)
    return " → ".join(airports) or None


def airline_of(itinerary: list | None) -> dict:
    """The airline of the first flight and the flight numbers in order, for the airline logo on lists (#75). Empty
    when the flights weren't recorded. The airline flown is shown to staff; it is not the supplier."""
    legs = [leg for leg in itinerary or [] if isinstance(leg, dict)]
    if not legs:
        return {}
    first = legs[0]
    code = (first.get("airline_code") or first.get("carrier") or "").strip().upper() or None
    numbers = [str(leg.get("flight_number")).strip() for leg in legs if leg.get("flight_number")]
    return {key: value for key, value in (("airline_code", code), ("airline_name", (first.get("airline_name") or "").strip() or None),
                                          ("flight_number", " / ".join(dict.fromkeys(numbers)) or None)) if value}


def person_booking(booking: BookingRow, visibility: FieldVisibility, ticket_numbers: list[str]) -> dict:
    """A saved person's booking history row (Customers & Travelers). Cost and profit only with cost and margin."""
    row = {
        "pnr": visible_pnr(booking, visibility), "product": booking.product, "route": route_of(booking.itinerary),
        "departure_local": (booking.itinerary or [{}])[0].get("departure_local"), "statuses": _statuses(booking),
        "ticket_numbers": ticket_numbers, "selling_price": _money(booking.total_minor, booking.currency),
        **airline_of(booking.itinerary),
    }
    if visibility.cost_and_margin:
        if cost_unknown(booking.import_source, booking.supplier_cost_minor, booking.total_minor, booking.cost_known):
            row["cost_unknown"] = True
        else:
            row["supplier_cost"] = _money(booking.supplier_cost_minor, booking.currency)
            row["profit"] = _money((booking.total_minor or 0) - (booking.supplier_cost_minor or 0), booking.currency)
    return row


def add_ticket_issue(detail: BookingDetail, tickets: list) -> None:
    """Each passenger's issue time and issuer (gateway#94). The admin detail only: agencies never get staff names."""
    by_position = {t.position: t for t in tickets}
    for passenger in detail.passengers or []:
        if ticket := by_position.get(passenger.position):
            passenger.ticket_issued_at, passenger.ticket_issued_by = ticket.issued_at, ticket.issued_by


def find_booking(bookings: Iterable[BookingRow], booking_id: str) -> BookingRow | None:
    return next((b for b in bookings if b.booking_id == booking_id and b.product in BOOKING_PRODUCTS), None)


def _add_breakdown(fare: BookingFare, booking: BookingRow, visibility: FieldVisibility) -> None:
    """The price as recorded at booking time (gateway#102). The supplier's own parts add up to its cost, so they need the
    cost and margin permission."""
    stored = booking.fare_breakdown or {}
    money = lambda key: _money(stored[key], booking.currency) if stored.get(key) is not None else None  # noqa: E731
    booked, searched, base = stored.get("booked_minor"), stored.get("searched_minor"), stored.get("base_fare_minor")
    fare.booked_price, fare.searched_price = money("booked_minor"), money("searched_minor")
    fare.base_fare, fare.discount = money("base_fare_minor"), money("discount_minor")
    if booked is not None and searched is not None:
        fare.price_difference = _money(booked - searched, booking.currency)
    if booked is not None and base is not None:
        fare.taxes_and_fees = _money(booked - base, booking.currency)
    if visibility.cost_and_margin:
        fare.taxes, fare.fees = money("supplier_taxes_minor"), money("supplier_fees_minor")
        fare.service_charge = money("supplier_service_charges_minor")


def build_detail(booking: BookingRow, visibility: FieldVisibility, people: People | None = None, today=None,
                 can_record_payments: bool = False, can_issue_tickets: bool = False) -> BookingDetail:
    billable = _money(booking.total_minor, booking.currency)
    fare = BookingFare(billable_price=billable)
    missing = list(SECTIONS_NOT_AVAILABLE)
    if people and people.travelers:
        missing.remove("passengers")
    if people and people.events:
        missing.remove("audit")
    if people and people.payments:
        missing.remove("payments")
    if people and any(t.ticket_number for t in people.travelers):
        missing.remove("tickets")
    if booking.itinerary:
        missing.remove("itinerary")
    detail = BookingDetail(
        sample=is_sample(booking), sample_label=data_label(booking), test=booking.is_test or None,
        booking_id=booking.booking_id, pnr=visible_pnr(booking, visibility), product=booking.product,
        customer_or_agency=customer_or_agency(booking), statuses=_statuses(booking), amount=billable,
        deadline=booking.hold_expires_at, created_at=booking.created_at, updated_at=booking.updated_at,
        fare=fare, sections_not_available=missing,
        can_record_payments=can_record_payments, can_issue_tickets=can_issue_tickets,
    )
    paid = sum(p.amount_minor for p in people.payments) if people else 0
    if people is not None:
        detail.amount_paid = _money(paid, booking.currency)
        detail.amount_due = _money(max((booking.total_minor or 0) - paid, 0), booking.currency)
    if people and people.payments:
        detail.payments = [
            BookingPayment(id=p.id, amount=_money(p.amount_minor, p.currency), method=p.method, received_into=p.received_into,
                           reference=p.reference, received_at=p.received_at, recorded_by_user_id=p.recorded_by_user_id,
                           recorded_by_role=p.recorded_by_role, recorded_at=p.recorded_at,
                           card_fee=_money(p.card_fee_minor, p.currency) if p.card_fee_minor else None)
            for p in people.payments
        ]
    if people is not None:
        _add_slips(detail, booking.booking_id)
    if people and people.customer:
        c = people.customer
        detail.customer = BookingCustomer(first_name=c.first_name, last_name=c.last_name, phone=f"+{c.phone_code} {c.phone}", email=c.email)
    if people and people.travelers:
        detail.passengers = [
            BookingPassenger(
                position=t.position, type=t.passenger_type, title=t.title, first_name=t.first_name, last_name=t.last_name,
                date_of_birth=t.date_of_birth, id_type=t.id_type, document_number=t.document_number,
                document_country=t.document_country, nationality=t.nationality, document_expiry=t.document_expiry,
                document_validity=pii.document_validity(t.document_expiry, today or datetime.now().date()),
                infant_of_position=t.infant_of_position, ticket_number=t.ticket_number,
            )
            for t in people.travelers
        ]
    if booking.itinerary:
        detail.itinerary = [BookingSegment.model_validate({**segment, "baggage": baggage.of_segment(segment).short(),
                                                           "baggage_detail": baggage.of_segment(segment).detail(),
                                                           "cabin": segment.get("cabin_class") or segment.get("cabin")})
                            for segment in booking.itinerary if isinstance(segment, dict)]
    if people and people.events:
        from app.services.group_holds import fare_terms_view  # late: group_holds imports this module's helpers
        detail.fare_terms = fare_terms_view(group_terms.acknowledgement(people.events))
        detail.audit = [BookingAuditEntry(action=e.action, actor_user_id=e.actor_user_id, actor_role=e.actor_role, actor_name=e.actor_name,
                                          at=e.created_at, details=e.details)
                        for e in people.events]
        from app.services.customer_emails import email_problems  # late: it imports the email templates

        problems = email_problems(people.events)
        if problems:
            detail.customer_email_problems = [CustomerEmailProblem(**problem) for problem in problems]
    unknown_cost = cost_unknown(booking.import_source, booking.supplier_cost_minor, booking.total_minor, booking.cost_known)
    if people and people.travelers and all(t.selling_minor is not None for t in people.travelers):
        per_type: dict[str, list] = {}
        for traveler in people.travelers:
            per_type.setdefault(traveler.passenger_type, []).append(traveler)
        fare.per_passenger = []
        for kind in ("ADT", "CHD", "INF"):
            if kind in per_type:
                group = per_type[kind]
                item = FarePerPassenger(passenger_type=kind, count=len(group), selling_each=_money(max(t.selling_minor for t in group), booking.currency))
                if visibility.cost_and_margin and not unknown_cost and all(t.cost_minor is not None for t in group):
                    item.supplier_cost_each = _money(max(t.cost_minor for t in group), booking.currency)
                fare.per_passenger.append(item)
    if booking.product == "group":
        due_zero = people is not None and paid >= (booking.total_minor or 0)
        detail.final_pnr = booking.final_pnr
        detail.group_ticketing_status = ticketing_status(booking.status, booking.ticket_status, booking.final_pnr, due_zero)
        detail.itinerary_available = detail.group_ticketing_status == "ticketed"
        # Paid in full: the final PNR can be recorded even after the hold time (gateway#109); unpaid past it can't.
        detail.can_edit_group_tickets = (can_issue_tickets and due_zero and booking.status in ("held", "confirmed", "ticket_issued")
                                         and not (booking.status == "held" and booking.hold_expires_at is not None and not paid
                                                  and booking.hold_expires_at <= datetime.now(booking.hold_expires_at.tzinfo)))
    detail.can_set_selling_price = (can_record_payments and booking.status in ("held", "pending_payment") and issuance_status(booking) == "not_issued"
                                    and not (people and people.payments) and bool(fare.per_passenger))
    _add_breakdown(fare, booking, visibility)
    if visibility.supplier_names and booking.provider:
        detail.provider = booking.provider
    if visibility.supplier_names:
        detail.source_type = booking.source_type
    if visibility.cost_and_margin:
        _add_profit(fare, booking)
        if unknown_cost:
            fare.cost_unknown = True
        else:
            cost = _money(booking.supplier_cost_minor, booking.currency)
            fare.supplier_cost = cost
            if booking.total_minor is not None:
                fare.margin = _money(booking.total_minor - booking.supplier_cost_minor, booking.currency)
        detail.supplier_payment = SupplierPayment(
            amount_due=fare.supplier_cost, hold_deadline=booking.hold_expires_at,
        )
    _add_finance_ops(detail, booking, visibility, can_record_payments)
    _add_customer_charges(detail, booking, people)
    return detail


def _add_customer_charges(detail: BookingDetail, booking: BookingRow, people) -> None:
    """travelian#495: reissue, void and penalty charges this customer owes, added to what is still to receive."""
    from fastapi import HTTPException
    from sqlalchemy.exc import SQLAlchemyError

    from app.db import servicing
    from app.db.booking_payments import CLOSED_STATUSES

    if people is None or detail.amount_due is None:
        return
    try:
        charged, refunded = servicing.customer_position(booking.booking_id)  # booking_id here is the reference
    except (HTTPException, SQLAlchemyError):  # supplementary: the booking still opens without it
        return
    if not charged:
        return
    currency = booking.currency or "PKR"
    accepted = detail.payment_shortfall.amount.amount_minor if detail.payment_shortfall else 0
    closed = booking.status in CLOSED_STATUSES
    due = servicing.booking_due(total_minor=booking.total_minor or 0, paid_minor=detail.amount_paid.amount_minor, accepted_minor=accepted,
                                charged_minor=charged, refunded_minor=refunded, open_booking=not closed,
                                imported=booking.import_source is not None)
    detail.servicing_charged = _money(charged, currency)
    detail.amount_due = _money(due, currency)


def _add_finance_ops(detail: BookingDetail, booking: BookingRow, visibility, can_record_payments: bool) -> None:
    """Migration 0037 (issue #202, D57): sold-through channel, accepted payment difference, supplier billable amount and
    settlement. Supplementary: the booking still opens without them (before the migration, or if they can't be read)."""
    from fastapi import HTTPException
    from sqlalchemy.exc import SQLAlchemyError

    from app.db import finance_ops
    from app.schemas.admin_bookings import PaymentShortfall, RefundCreditOption

    try:
        extras = finance_ops.booking_extras(booking.booking_id)
    except (HTTPException, SQLAlchemyError):
        extras = None
    if extras is None:
        if detail.supplier_payment is not None:
            detail.supplier_payment.available = False
        return
    currency = booking.currency or "PKR"
    detail.sold_through = extras.sold_through
    detail.can_edit_sold_through = can_record_payments
    if extras.shortfall:
        detail.payment_shortfall = PaymentShortfall(amount=_money(extras.shortfall.amount_minor, currency), reason_kind=extras.shortfall.reason_kind,  # type: ignore[arg-type]
                                                    reason=finance_ops.SHORTFALL_KINDS[extras.shortfall.reason_kind], note=extras.shortfall.note,
                                                    recorded_at=extras.shortfall.recorded_at)
        if detail.amount_due is not None:
            detail.amount_due = _money(max((booking.total_minor or 0) - extras.paid_minor - extras.shortfall.amount_minor, 0), currency)
    detail.can_accept_shortfall = (can_record_payments and extras.shortfall is None and 0 < extras.paid_minor < (booking.total_minor or 0))
    if detail.supplier_payment is not None and visibility.cost_and_margin:
        g = extras.billing
        sp = detail.supplier_payment
        sp.can_edit = can_record_payments
        sp.suppliers = [{"id": i, "name": n} for i, n in extras.suppliers]
        sp.refund_credits = [RefundCreditOption(id=r.id, number=r.number, remaining=_money(r.remaining_minor, currency), reason=r.reason,
                                                booking_reference=r.booking_reference) for r in extras.refund_credits]
        if g is not None:
            sp.billable_amount = _money(g.billable_minor, currency)
            sp.amount_due = sp.billable_amount  # issue #202: one figure for what the supplier is owed
            sp.supplier_id, sp.supplier_name = g.supplier_id, g.supplier_name
            sp.settlement_method, sp.refund_number, sp.settled_at, sp.note = g.settlement_method, g.refund_number, g.settled_at, g.note  # type: ignore[assignment]
            sp.credit_used = _money(g.credit_used_minor, currency) if g.credit_used_minor else None
        elif booking.provider:
            sp.supplier_id = next((i for i, _ in extras.suppliers if i == booking.provider), None)
            sp.supplier_name = next((n for i, n in extras.suppliers if i == booking.provider), None)
