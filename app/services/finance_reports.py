"""Profit and finance reports (travelian#70). One calculation for the booking, the reports and the dashboard tiles.

- A sale is what the dashboard counts as a sale (app.services.admin_dashboard.is_sale), dated by when the booking was
  made, in Pakistan time.
- Profit per booking: app.services.finance_profit.calculate (selling + fees charged - supplier actual charge - payment
  fees - refunds paid). A booking whose cost is not known adds nothing to a profit total and is counted in
  profit_not_known instead (never as 0).
- All sums are integer paisa, PKR (bookings in another currency are left out of money totals and counted apart).
"""

from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from typing import Iterable
from zoneinfo import ZoneInfo

from sqlalchemy import text

from app.db import agencies
from app.db.finance import SERVICING_SOURCES
from app.db.bookings import BookingRow
from app.services.finance_profit import Profit, ProfitInputs, calculate

PKT = ZoneInfo("Asia/Karachi")
CLOSED = ("cancelled", "expired", "hold_failed", "hold_pending", "hold_unrecorded")


@dataclass
class Extras:
    charges: list[int] = field(default_factory=list)
    fees: list[int] = field(default_factory=list)
    card_fees: int = 0
    refunds_paid: list[int] = field(default_factory=list)
    card_payments_without_fee: int = 0
    paid_minor: int = 0
    shortfall_minor: int = 0
    billable_minor: int | None = None
    servicing: list[int] = field(default_factory=list)
    recharged_minor: int = 0


def load_extras(references: Iterable[str]) -> dict[str, Extras]:
    """Supplier charges, payment fees, card fees, paid refunds and money received per booking, in four queries."""
    refs = list(dict.fromkeys(references))
    out: dict[str, Extras] = {ref: Extras() for ref in refs}
    if not refs:
        return out
    with agencies.application_engine().begin() as connection:
        for ref, amount, source in connection.execute(text(
                "SELECT b.reference, s.amount_minor, s.source FROM supplier_charges s JOIN bookings b ON b.id = s.booking_id WHERE b.reference = ANY(:r)"),
                {"r": refs}).all():
            (out[ref].servicing if source in SERVICING_SOURCES else out[ref].charges).append(amount)
        from app.db import servicing

        if servicing.available(connection):
            for ref, passed in connection.execute(text(
                    "SELECT b.reference, SUM(s.passed_on_minor)::bigint FROM servicing_charges s JOIN bookings b ON b.id = s.booking_id"
                    " WHERE b.reference = ANY(:r) GROUP BY b.reference"), {"r": refs}).all():
                out[ref].recharged_minor = passed
        for ref, amount in connection.execute(text(
                "SELECT b.reference, f.amount_minor FROM payment_fees f JOIN booking_payments p ON p.id = f.payment_id"
                " JOIN bookings b ON b.id = p.booking_id WHERE b.reference = ANY(:r)"), {"r": refs}).all():
            out[ref].fees.append(amount)
        for ref, paid, card, missing in connection.execute(text(
                "SELECT b.reference, COALESCE(SUM(p.amount_minor), 0)::bigint, COALESCE(SUM(p.card_fee_minor), 0)::bigint,"
                " count(*) FILTER (WHERE p.method = 'payfast' AND NOT EXISTS (SELECT 1 FROM payment_fees f WHERE f.payment_id = p.id))"
                " FROM booking_payments p JOIN bookings b ON b.id = p.booking_id WHERE b.reference = ANY(:r) GROUP BY b.reference"),
                {"r": refs}).all():
            out[ref].paid_minor, out[ref].card_fees, out[ref].card_payments_without_fee = paid, card, missing
        for ref, amount in connection.execute(text(
                "SELECT b.reference, r.amount_minor FROM refunds r JOIN bookings b ON b.id = r.booking_id"
                " WHERE b.reference = ANY(:r) AND r.status = 'paid'"), {"r": refs}).all():
            out[ref].refunds_paid.append(amount)
        from app.db import online_attempts

        if online_attempts.has_finance_ops(connection):
            for ref, amount in connection.execute(text(
                    "SELECT b.reference, s.amount_minor FROM booking_payment_shortfalls s JOIN bookings b ON b.id = s.booking_id"
                    " WHERE b.reference = ANY(:r)"), {"r": refs}).all():
                out[ref].shortfall_minor = amount
            for ref, amount in connection.execute(text(
                    "SELECT b.reference, g.billable_minor FROM booking_supplier_billing g JOIN bookings b ON b.id = g.booking_id"
                    " WHERE b.reference = ANY(:r)"), {"r": refs}).all():
                out[ref].billable_minor = amount
    return out


def profit_for(row: BookingRow, extras: Extras) -> Profit:
    return calculate(ProfitInputs(
        selling_minor=row.total_minor or 0, stored_cost_minor=row.supplier_cost_minor,
        cost_known=row.cost_known and not (row.import_source is not None and row.supplier_cost_minor == row.total_minor),
        fees_charged_minor=extras.card_fees, supplier_charges_minor=extras.charges, payment_fees_minor=extras.fees,
        refunds_paid_minor=extras.refunds_paid, card_payments_without_fee=extras.card_payments_without_fee, shortfall_minor=extras.shortfall_minor,
        billable_minor=extras.billable_minor, servicing_minor=extras.servicing, recharged_minor=extras.recharged_minor))


def _entry_extras(numbers: list[str]) -> dict[str, Extras]:
    """Ticket Sale Entries ("TSE-12"): their reissue, void and penalty charges (travelian#495)."""
    from app.db import servicing

    if not numbers:
        return {}
    with agencies.application_engine().begin() as connection:
        ids = dict(connection.execute(text("SELECT id, 'TSE-' || number FROM ticket_sale_entries WHERE 'TSE-' || number = ANY(:n)"),
                                      {"n": numbers}).all())
        charges = servicing.for_entries(connection, list(ids))
    return {ids[sale_id]: Extras(servicing=[c.amount_minor for c in found], recharged_minor=sum(c.passed_on_minor for c in found))
            for sale_id, found in charges.items()}


def profits(rows: Iterable[BookingRow]) -> dict[str, Profit]:
    """A Ticket Sale Entry (issue 320) has no payments or refunds of its own: its profit is sale - cost, less its own reissue,
    void and penalty charges that nobody else pays."""
    rows = list(rows)
    extras = load_extras(row.booking_id for row in rows if not row.is_ticket_sale)
    extras.update(_entry_extras([row.booking_id for row in rows if row.is_ticket_sale]))
    return {row.booking_id: profit_for(row, extras.get(row.booking_id) or Extras()) for row in rows}


@dataclass
class Totals:
    bookings: int = 0
    sales_minor: int = 0
    fees_charged_minor: int = 0
    supplier_charge_minor: int = 0
    payment_fees_minor: int = 0
    refunds_minor: int = 0
    profit_minor: int = 0
    profit_not_known: int = 0
    payment_fees_missing: int = 0
    other_currency: int = 0

    def add(self, row: BookingRow, profit: Profit) -> None:
        self.bookings += 1
        if (row.currency or "PKR").upper() != "PKR":
            self.other_currency += 1
            return
        self.sales_minor += profit.selling_minor
        self.fees_charged_minor += profit.fees_charged_minor
        self.payment_fees_minor += profit.payment_fees_minor
        self.refunds_minor += profit.refunds_minor
        if profit.profit_minor is None:
            self.profit_not_known += 1
        else:
            self.supplier_charge_minor += profit.supplier_charge_minor or 0
            self.profit_minor += profit.profit_minor
        if profit.missing:
            self.payment_fees_missing += 1


def pkt_day(value: datetime) -> date:
    return value.astimezone(PKT).date()


def bucket(day: date, granularity: str) -> date:
    if granularity == "week":
        return day - timedelta(days=day.weekday())
    if granularity == "month":
        return day.replace(day=1)
    return day


def sales_in(rows: Iterable[BookingRow], start: date | None, end: date | None, product: str | None = None) -> list[BookingRow]:
    from app.services.admin_dashboard import is_sale

    out = []
    for row in rows:
        if not is_sale(row) or row.created_at is None or (product and row.product != product):
            continue
        day = pkt_day(row.created_at)
        if (start and day < start) or (end and day > end):
            continue
        out.append(row)
    return out


def for_channel(rows: Iterable[BookingRow], channel: str | None, agency_id: str | None) -> list[BookingRow]:
    """b2b: an agency's bookings; b2c: the others; agency_id: one agency's."""
    return [row for row in rows if (channel is None or (row.agency_id is not None) == (channel == "b2b"))
            and (agency_id is None or row.agency_id == agency_id)]


def by_period(sales: list[BookingRow], profit_map: dict[str, Profit], granularity: str) -> list[tuple[date, Totals]]:
    groups: dict[date, Totals] = defaultdict(Totals)
    for row in sales:
        groups[bucket(pkt_day(row.created_at), granularity)].add(row, profit_map[row.booking_id])
    return sorted(groups.items())


def receivables(rows: Iterable[BookingRow], paid: dict[str, int]) -> list[tuple[BookingRow, int]]:
    """Bookings still open (not cancelled or expired) with money still to collect: total - received."""
    out = []
    for row in rows:
        if row.status in CLOSED or row.status in ("requested", "paid_not_ticketed") or not row.total_minor:
            continue
        due = row.total_minor - paid.get(row.booking_id, 0)
        if due > 0:
            out.append((row, due))
    return sorted(out, key=lambda item: -item[1])


def supplier_spend(start: datetime | None, end: datetime | None, only: set[str] | None = None) -> list[tuple[date, str, int, int]]:
    """(day, provider, ticket charges, top-ups) per PKT day. `only`: these bookings' charges, and no top-ups."""
    where, params = "", {}
    charges = ""
    if only is not None:
        charges, params["only"] = " WHERE booking_id IN (SELECT id FROM bookings WHERE reference = ANY(:only))", sorted(only)
    if start:
        where += " AND at >= :start"
        params["start"] = start
    if end:
        where += " AND at < :end"
        params["end"] = end
    top_ups = "" if only is not None else ("UNION ALL SELECT occurred_at, provider_id, 0, amount_minor FROM supplier_wallet_entries"
                                           " WHERE kind = 'top_up'")
    with agencies.application_engine().begin() as connection:
        return [tuple(r) for r in connection.execute(text(f"""
            SELECT (at AT TIME ZONE 'Asia/Karachi')::date AS day, provider, SUM(charge)::bigint, SUM(top_up)::bigint FROM (
              SELECT recorded_at AS at, COALESCE(provider_id, 'unknown') AS provider, amount_minor AS charge, 0 AS top_up FROM supplier_charges{charges}
              {top_ups}
            ) s WHERE true {where} GROUP BY 1, 2 ORDER BY 1, 2"""), params).all()]


def payments_by_method(start: datetime | None, end: datetime | None, only: set[str] | None = None) -> list[tuple[str, str, int, int, int]]:
    """(method, account, count, amount, card fees) of money received in the range (`only`: for these bookings)."""
    where, params = "", {}
    if only is not None:
        where, params["only"] = " AND p.booking_id IN (SELECT id FROM bookings WHERE reference = ANY(:only))", sorted(only)
    if start:
        where += " AND p.received_at >= :start"
        params["start"] = start
    if end:
        where += " AND p.received_at < :end"
        params["end"] = end
    with agencies.application_engine().begin() as connection:
        return [tuple(r) for r in connection.execute(text(
            "SELECT p.method, COALESCE(a.label, p.received_into), count(*), SUM(p.amount_minor)::bigint, SUM(p.card_fee_minor)::bigint"
            " FROM booking_payments p LEFT JOIN payment_accounts a ON a.id = p.account_id"
            f" WHERE p.currency = 'PKR' {where} GROUP BY 1, 2 ORDER BY 1, 2"), params).all()]


def paid_by_booking(references: Iterable[str]) -> dict[str, int]:
    refs = [ref for ref in dict.fromkeys(references) if not ref.startswith("TSE-")]  # entries: BookingRow.ticket_sale_received_minor
    if not refs:
        return {}
    with agencies.application_engine().begin() as connection:
        return dict(connection.execute(text(
            "SELECT b.reference, COALESCE(SUM(p.amount_minor), 0)::bigint FROM bookings b LEFT JOIN booking_payments p ON p.booking_id = b.id"
            " WHERE b.reference = ANY(:r) GROUP BY b.reference"), {"r": refs}).all())
