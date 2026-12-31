"""Admin Dashboard home figures, computed server-side.

Queue rules mirror the portal's Flight Operations queues
(src/lib/flight-operation-queues.ts) so card counts match those lists, except
the expiring-holds window, which is the DASHBOARD_EXPIRING_HOLD_HOURS setting.
"""

from __future__ import annotations

import calendar
from collections.abc import Iterable
from dataclasses import dataclass
from datetime import date, datetime, timedelta

from app.services.pricing import cost_unknown
from app.schemas.admin_dashboard import (
    AttentionItem, AttentionQueue, BookingReport, BusinessResults, DashboardFilterOptions,
    CurrencyAmount, DashboardSummary, FilterOption, NeedsAction, Period, Product, ProductResults, ReportBucket,
)
from app.db.booking_owners import Owner
from app.db.bookings import BookingRow
from app.schemas.booking_common import BookingOwnerView

DASHBOARD_PRODUCTS: dict[str, str] = {"flight": "Flights", "group": "Group", "hotel": "Hotels", "umrah": "Umrah"}
#: The Product filter and the per-product split (All / Flights / Group). Hotel and Umrah count under All.
TRACKED_PRODUCTS: dict[str, str] = {"flight": "Flights", "group": "Group"}
OPEN_HOLD = {"held", "pending_payment"}
CLOSED = {"cancelled", "expired"}


@dataclass(frozen=True)
class DashboardQuery:
    period: Period = "all"
    product: Product | None = None
    provider: str | None = None  # lower-case provider name
    channel: str | None = None  # "b2c" or "b2b"
    agency: str | None = None  # agency id


def channel_of(booking: BookingRow) -> str:
    """b2b: an agency's booking; b2c: the others (the website and Travelian staff). As on Finance > Reports."""
    return "b2b" if booking.agency_id is not None else "b2c"


# ---------- periods (local calendar of DASHBOARD_TIMEZONE) ----------

def _start_of_day(value: datetime) -> datetime:
    return value.replace(hour=0, minute=0, second=0, microsecond=0)


def _add_months(value: datetime, months: int) -> datetime:
    month_index = value.month - 1 + months
    year, month = value.year + month_index // 12, month_index % 12 + 1
    day = min(value.day, calendar.monthrange(year, month)[1])
    return value.replace(year=year, month=month, day=day)


def period_range(period: Period, now: datetime) -> tuple[datetime, datetime, bool] | None:
    """(start, end, end_exclusive) in now's timezone; None for "all"."""
    today = _start_of_day(now)
    month = today.replace(day=1)
    year = month.replace(month=1)
    match period:
        case "all":
            return None
        case "today":
            return today, now, False
        case "yesterday":
            return today - timedelta(days=1), today, True
        case "last-week":
            return today - timedelta(days=6), now, False
        case "last-two-weeks":
            return today - timedelta(days=13), now, False
        case "this-month":
            return month, now, False
        case "last-month":
            return _add_months(month, -1), month, True
        case "last-three-months":
            return _start_of_day(_add_months(now, -3)), now, False
        case "last-six-months":
            return _start_of_day(_add_months(now, -6)), now, False
        case "this-year":
            return year, now, False
        case "last-year":
            return year.replace(year=year.year - 1), year, True
    raise ValueError(f"Unknown period {period!r}")


def in_period(booking: BookingRow, period: Period, now: datetime) -> bool:
    bounds = period_range(period, now)
    if bounds is None:
        return True
    if booking.created_at is None:
        return False
    start, end, exclusive = bounds
    return start <= booking.created_at and (booking.created_at < end if exclusive else booking.created_at <= end)


# ---------- queue rules ----------

def due_ahead(booking: BookingRow, now: datetime) -> bool:
    """The booking's due time (hold expiry) is still in the future. Needs-action cards and the Attention Queue only
    list these: a past due time is never listed, whatever the stored status (server time; aware datetimes compare in UTC)."""
    return booking.hold_expires_at is not None and booking.hold_expires_at > now


def is_pending_issuance(booking: BookingRow, now: datetime) -> bool:
    """Flights and Group Ticketing: paid or confirmed and waiting for a ticket: also a fully paid hold, or one with
    issuance requested or in progress. Flights (and Ticket Sale Entries): only while the due time is ahead. A group
    booking needs no due time: once paid in full its hold time no longer ends it (gateway#109). Issued and unknown
    issuance are not pending."""
    if booking.product not in TRACKED_PRODUCTS or booking.ticket_status in ("issued", "unknown"):
        return False
    group_booking = booking.product == "group" and not booking.is_ticket_sale
    if not group_booking and not due_ahead(booking, now):
        return False
    if booking.status in {"payment_received", "confirmed"}:
        return True
    in_progress = booking.ticket_status in ("requested", "processing")
    if booking.status in OPEN_HOLD:
        return in_progress or booking.payment_status == "paid"
    return in_progress and not group_booking  # a group booking that ended (expired, cancelled, ...) is not waiting


def is_payment_pending(booking: BookingRow, now: datetime) -> bool:
    """Money still to collect, on every product (travelian#368): a booking held or waiting for payment, not fully paid,
    with its due time ahead; or a Ticket Sale Entry sold and not fully received (no due time: until it is paid)."""
    if booking.is_ticket_sale:
        return is_sale(booking) and (booking.total_minor or 0) > booking.ticket_sale_received_minor
    return booking.status in OPEN_HOLD and booking.payment_status != "paid" and due_ahead(booking, now)


def expires_within(booking: BookingRow, now: datetime, window: timedelta) -> bool:
    """A hold whose deadline is ahead and inside the expiring window."""
    return booking.status in OPEN_HOLD and due_ahead(booking, now) and booking.hold_expires_at <= now + window


def is_expiring_hold(booking: BookingRow, now: datetime, window: timedelta) -> bool:
    """The dashboard's Expiring holds: flights only (the card opens Bookings > Flights)."""
    return booking.product == "flight" and expires_within(booking, now, window)


#: Most urgent first: each booking is listed once, under the first kind it matches.
ATTENTION_KINDS = ("hold_expiring", "payment_pending", "pending_issuance")


def is_unknown_issuance(booking: BookingRow) -> bool:
    """gateway#85: issuing timed out or was unclear (Booking detail's Unknown issuance, with its read-only check). Flights only,
    like the other issuance cards, so the card and its Bookings > Flights list agree."""
    return booking.product == "flight" and booking.ticket_status == "unknown"


def attention_kind(booking: BookingRow, now: datetime, window: timedelta) -> str | None:
    """The one Attention Queue kind of a booking (None: not listed). The needs-action cards count exactly these, so a
    card's number equals its rows in the queue. The Bookings list filters by this same function."""
    if is_expiring_hold(booking, now, window):
        return "hold_expiring"
    if is_payment_pending(booking, now):
        return "payment_pending"
    if is_pending_issuance(booking, now):
        return "pending_issuance"
    return None


def is_issued_ticket(booking: BookingRow) -> bool:
    return booking.product in TRACKED_PRODUCTS and booking.status not in CLOSED and (
        booking.status == "ticket_issued" or booking.ticket_status == "issued"
    )


def is_open_hold(booking: BookingRow, now: datetime) -> bool:
    """Held (the Bookings "On hold" card): held or pending payment with the expiry still ahead."""
    return booking.status in OPEN_HOLD and due_ahead(booking, now)


def is_paid(booking: BookingRow) -> bool:
    return booking.payment_status == "paid" and booking.status not in CLOSED


def is_sale(booking: BookingRow) -> bool:
    return booking.status not in CLOSED and (
        booking.payment_status == "paid" or booking.status in {"payment_received", "ticket_issued"}
        or booking.ticket_status == "issued"
    )


def scoped(bookings: Iterable[BookingRow], query: DashboardQuery) -> list[BookingRow]:
    """Dashboard products only (retired Tour/Visa excluded), then product/provider filters."""
    return [
        booking for booking in bookings
        if booking.product in DASHBOARD_PRODUCTS
        and (query.product is None or booking.product == query.product)
        and (query.provider is None or (booking.provider or "").lower() == query.provider)
        and (query.channel is None or channel_of(booking) == query.channel)
        and (query.agency is None or booking.agency_id == query.agency)
    ]


# ---------- responses ----------

def build_counted_summary(bookings: Iterable[BookingRow], query: DashboardQuery, now: datetime, window_hours: int,
                          can_see_margin: bool, profit_loader=None) -> DashboardSummary:
    """travelian#380: test bookings are in no figure; travelian#469: how many are left out, so the page can say so."""
    rows = list(bookings)
    summary = build_summary([b for b in rows if not b.is_test], query, now, window_hours, can_see_margin, profit_loader)
    summary.test_bookings = len(scoped([b for b in rows if b.is_test], query)) or None
    return summary


def build_summary(
    bookings: Iterable[BookingRow], query: DashboardQuery, now: datetime, window_hours: int, can_see_margin: bool,
    profit_loader=None,
) -> DashboardSummary:
    bookings = list(bookings)  # iterated more than once below
    window = timedelta(hours=window_hours)
    selected = scoped(bookings, query)
    period_rows = [booking for booking in selected if in_period(booking, query.period, now)]
    sales = [booking for booking in period_rows if is_sale(booking)]
    # travelian#70: with a loader, gross profit is the finance profit (the same numbers as Finance > Reports).
    profits = profit_loader(sales) if (profit_loader and can_see_margin) else None

    total_sales, gross_profit = money_by_currency(sales, profits)
    by_product = None
    if query.product is None:
        by_product = []
        for product, label in TRACKED_PRODUCTS.items():
            rows = [booking for booking in period_rows if booking.product == product]
            product_sales, product_profit = money_by_currency([booking for booking in rows if is_sale(booking)], profits)
            by_product.append(ProductResults(
                product=product, label=label, total_bookings=len(rows), held=sum(is_open_hold(b, now) for b in rows),
                paid=sum(is_paid(b) for b in rows), issued_tickets=sum(is_issued_ticket(b) for b in rows),
                total_sales=product_sales, gross_profit=product_profit if can_see_margin else None,
            ))

    return DashboardSummary(
        generated_at=now,
        # Any imported row anywhere in the table, regardless of filters (Southair holds are not imports).
        contains_sample_data=any(booking.import_source not in (None, "southair_uat") for booking in bookings),
        needs_action=NeedsAction(
            # The same classification as the Attention Queue: a card's number equals its rows there.
            pending_issuance=sum(attention_kind(booking, now, window) == "pending_issuance" for booking in selected),
            payment_pending=sum(attention_kind(booking, now, window) == "payment_pending" for booking in selected),
            expiring_holds=sum(attention_kind(booking, now, window) == "hold_expiring" for booking in selected),
            expiring_window_hours=window_hours,
            unknown_issuance=sum(is_unknown_issuance(booking) for booking in selected),
        ),
        business=BusinessResults(
            total_bookings=len(period_rows),
            held=sum(is_open_hold(booking, now) for booking in period_rows),
            paid=sum(is_paid(booking) for booking in period_rows),
            issued_tickets=sum(is_issued_ticket(booking) for booking in period_rows),
            total_sales=total_sales,
            gross_profit=gross_profit if can_see_margin else None,
            by_product=by_product,
        ),
    )


def money_by_currency(sales: list[BookingRow], profits: dict | None = None) -> tuple[list[CurrencyAmount], list[CurrencyAmount]]:
    """Sales and gross profit summed per currency (PKR first, then A-Z; PKR 0 when there are no sales). A sum is null
    (n/a) when a booking in it has no total, or for profit, no real supplier cost; never a guessed 0.
    With `profits` (travelian#70, app.services.finance_reports.profits): profit is the finance profit of each booking
    (selling + fees charged - supplier charge - payment fees - refunds), summed over bookings whose profit is known;
    the others are counted in profit_not_known instead. The same numbers as Finance > Reports."""
    by_currency: dict[str, list[BookingRow]] = {"PKR": []} if not sales else {}
    for booking in sales:
        by_currency.setdefault((booking.currency or "PKR").upper(), []).append(booking)
    sales_out, profit_out = [], []
    for currency in sorted(by_currency, key=lambda c: (c != "PKR", c)):
        rows = by_currency[currency]
        priced = all(b.total_minor is not None for b in rows)
        costed = priced and not any(cost_unknown(b.import_source, b.supplier_cost_minor, b.total_minor, b.cost_known) for b in rows)
        sales_out.append(CurrencyAmount(currency=currency, amount_minor=sum(b.total_minor or 0 for b in rows) if priced else None))
        if profits is not None and priced:
            known = [profits[b.booking_id].profit_minor for b in rows if b.booking_id in profits and profits[b.booking_id].profit_minor is not None]
            profit_out.append(CurrencyAmount(currency=currency, amount_minor=sum(known), profit_not_known=len(rows) - len(known)))
            continue
        profit_out.append(CurrencyAmount(currency=currency, amount_minor=sum((b.total_minor or 0) - (b.supplier_cost_minor or 0) for b in rows)
                                         if costed else None))
    return sales_out, profit_out


def report_granularity(days: int) -> str:
    if days <= 31:
        return "day"
    if days <= 183:
        return "week"
    return "month"


def _bucket_start(value: date, granularity: str) -> date:
    if granularity == "day":
        return value
    if granularity == "week":
        return value - timedelta(days=value.weekday())  # Monday
    return value.replace(day=1)


def _next(value: date, granularity: str) -> date:
    if granularity == "day":
        return value + timedelta(days=1)
    if granularity == "week":
        return value + timedelta(days=7)
    return (value.replace(day=28) + timedelta(days=4)).replace(day=1)


def build_booking_report(bookings: Iterable[BookingRow], period: Period, now: datetime) -> BookingReport:
    """Follows the date filter only; every bucket in a bounded period is returned."""
    tz = now.tzinfo
    rows = [
        booking for booking in scoped(bookings, DashboardQuery())
        if booking.created_at is not None and in_period(booking, period, now)
    ]
    if not rows:
        return BookingReport(granularity="day", timezone=str(tz), buckets=[])

    local_days = [booking.created_at.astimezone(tz).date() for booking in rows]
    bounds = period_range(period, now)
    if bounds:
        start, end, exclusive = bounds
        first, last = start.date(), (end - timedelta(microseconds=1) if exclusive else end).date()
    else:
        first, last = min(local_days), max(local_days)
    granularity = report_granularity((last - first).days + 1)

    buckets: dict[date, ReportBucket] = {}
    cursor = _bucket_start(first, granularity)
    while cursor <= last:
        buckets[cursor] = ReportBucket(start=cursor, bookings=0, issued=0)
        cursor = _next(cursor, granularity)
    for booking, day in zip(rows, local_days):
        bucket = buckets.get(_bucket_start(day, granularity))
        if bucket is None:
            continue
        bucket.bookings += 1
        bucket.issued += int(is_issued_ticket(booking))
    return BookingReport(granularity=granularity, timezone=str(tz), buckets=list(buckets.values()))


def build_attention_queue(
    bookings: Iterable[BookingRow], query: DashboardQuery, now: datetime, window_hours: int, limit: int,
    owners: dict[str, Owner] | None = None,
) -> AttentionQueue:
    """Each booking once, under its most urgent kind; soonest due first. A past due time is never shown.
    Ignores the date filter."""
    window = timedelta(hours=window_hours)
    items: list[AttentionItem] = []
    for booking in scoped(bookings, query):
        kind = attention_kind(booking, now, window)
        if kind is not None:
            owner = (owners or {}).get(booking.booking_id)  # gateway#88: back office only
            items.append(AttentionItem(booking_id=booking.booking_id, reference=booking.pnr or booking.booking_id,
                                       type=kind, due_at=booking.hold_expires_at if due_ahead(booking, now) else None,
                                       owner=BookingOwnerView(user_id=owner.user_id, name=owner.name) if owner else None))
    # Ticket Sale Entries, and group bookings paid past their hold time or with none, have no due time: after the timed items.
    latest = datetime.max.replace(tzinfo=now.tzinfo)
    items.sort(key=lambda item: (item.due_at or latest, ATTENTION_KINDS.index(item.type), item.booking_id))
    return AttentionQueue(total=len(items), items=items[:limit])


def agency_options(bookings: Iterable[BookingRow]) -> list[FilterOption]:
    """The agencies with a booking here, by name."""
    agencies = {(b.agency_id, b.agency_name or b.agency_id) for b in bookings if b.agency_id}
    return [FilterOption(value=v, label=l) for v, l in sorted(agencies, key=lambda a: a[1].lower())]


def build_filter_options(bookings: Iterable[BookingRow]) -> DashboardFilterOptions:
    providers: dict[str, str] = {}
    for booking in scoped(bookings, DashboardQuery()):
        if booking.provider:
            providers.setdefault(booking.provider.lower(), booking.provider)
    return DashboardFilterOptions(
        products=[FilterOption(value=value, label=label) for value, label in TRACKED_PRODUCTS.items()],
        providers=[FilterOption(value=value, label=label) for value, label in sorted(providers.items(), key=lambda pair: pair[1].lower())],
    )
