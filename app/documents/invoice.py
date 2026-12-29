"""An invoice as a document: of a converted PNR (the amounts the agent typed), or an agency's sale invoice for a booking.
One table (# / Description / Qty / Rate / Amount): flights and passengers are muted lines under the ticket, hotel stays are
numbered lines like any other item. Never printed: supplier names, supplier cost or markup."""

from __future__ import annotations

from datetime import date, datetime

from app.documents import common
from app.documents.common import money
from app.documents.model import Box, Cell, Column, Document, Section
from app.services import itinerary_pdf as base

_GENERATED = "This is a computer-generated invoice."
_PNR_TERMS = ("Fares are subject to availability at the time of ticketing. Hotel rates are per room per night. "
              "Visa approval is at the discretion of the embassy.")
_COLUMNS = [Column("#", "c", "narrow"), Column("Description"), Column("Qty", "c"), Column("Rate", "r"), Column("Amount", "r")]

#: (description, muted lines under it, quantity, rate, amount), money in minor units.
Line = tuple[str, list[str], int, int, int]


def _stamp(document: Document, paid: int, total: int, ticketed: bool = False) -> None:
    if ticketed or paid >= total:
        document.stamp = "CONFIRMED"
    else:
        document.stamp, document.stamp_warning = ("PARTLY PAID" if paid > 0 else "UNPAID"), True


def _table(lines: list[Line], currency: str) -> Section:
    rows = [[Cell(str(number)), Cell(description, sub), Cell(str(quantity)), Cell(money(rate, currency)), Cell(money(amount, currency))]
            for number, (description, sub, quantity, rate, amount) in enumerate(lines, 1)]
    return Section(_COLUMNS, rows)


def _dates(first: date, last: date) -> str:
    if first == last:
        return common.day(first)
    if (first.year, first.month) == (last.year, last.month):
        return f"{first.day}–{common.day(last)}"
    start = f"{first.day} {first:%b}" if first.year == last.year else common.day(first)
    return f"{start} – {common.day(last)}"


def _route(segments: list[dict]) -> str:
    """'LHE ⇄ DXB' for a return trip, else 'LHE → DXB'."""
    if not segments:
        return ""
    origin = (segments[0].get("origin") or "").upper()
    out = [s for s in segments if s.get("direction") != "return"] or segments
    back = (segments[-1].get("destination") or "").upper() == origin and len(segments) > 1
    turn = out[-1] if len(out) < len(segments) else segments[(len(segments) - 1) // 2]
    destination = ((turn if back else segments[-1]).get("destination") or "").upper()
    return f"{origin} {'⇄' if back else '→'} {destination}" if origin and destination else ""


def _flight_line(segments: list[dict]) -> str:
    """'EK 623 / EK 622 · Economy · 12–26 Mar 2027', with only what the flights carry."""
    numbers = " / ".join(number for number in (base.airline_of(s)[2] for s in segments) if number)
    cabins = " / ".join(dict.fromkeys(s["cabin"] for s in segments if s.get("cabin")))
    days = []
    for segment in segments:
        try:
            days.append(datetime.fromisoformat(segment.get("departure_local") or "").date())
        except ValueError:
            pass
    return " · ".join(part for part in (numbers, cabins, _dates(min(days), max(days)) if days else "") if part)


def _stay(hotel) -> Line:
    nights = (hotel.check_out - hotel.check_in).days
    facts = [_dates(hotel.check_in, hotel.check_out), f"{nights} night{'' if nights == 1 else 's'}",
             f"{hotel.rooms} room{'' if hotel.rooms == 1 else 's'}", hotel.room_type, hotel.meal]
    quantity = hotel.rooms * nights
    return (", ".join(part for part in (hotel.hotel, hotel.city) if part), [" · ".join(part for part in facts if part)],
            quantity, hotel.rate_minor, quantity * hotel.rate_minor)


def _name(traveler) -> str:
    return " ".join(part for part in (base.title_text(traveler.title), traveler.first_name, traveler.last_name) if part)


def from_pnr(invoice, conversion, travelers: list, brand, accounts: list, now: datetime, pnr: str | None) -> Document:
    """invoice: app.schemas.pnr_converter.PnrInvoice. accounts: the bank accounts customers pay into (Travelian's only)."""
    meta = [[("PNR", pnr)]] if pnr else []
    meta.append([("Invoice", invoice.invoice_number)])
    meta.append([("Date", common.day(now.astimezone(base.PKT)))])
    result = Document("INVOICE", brand, meta, title=f"{brand.name} invoice {invoice.invoice_number}".strip(), style="q")
    details = [line.strip() for line in (invoice.bill_to_details or "").split("\n") if line.strip()]
    result.boxes = [Box("Bill to", invoice.bill_to_name.strip(), details)]
    if accounts:
        bank, payment = [
            Box("Bank account details", lines=[" · ".join(part for part in (
                account.bank_name, account.account_title,
                f"Account {account.account_number}" if account.account_number else None,
                f"IBAN {account.iban}" if account.iban else None) if part) for account in accounts]),
            Box("Payment details", lines=[f"Bank transfer · Ref {invoice.invoice_number}"])]
        result.boxes.append(bank)
        result.under_boxes = [payment]
    segments = [{"origin": f.origin.code, "destination": f.destination.code, "departure_local": f.departure_local,
                 "airline_code": f.airline_code, "airline_name": f.airline_name,
                 "flight_number": f"{f.airline_code}{f.flight_number}"} for f in conversion.flights]
    # The agent types the items; the trip and who travels go under the first one (the ticket).
    under = [" · ".join(part for part in (_route(segments), _flight_line(segments)) if part)] if segments else []
    if travelers:
        under.append(", ".join(_name(t) for t in travelers))
    lines: list[Line] = [(line.description, under if number == 0 else [], line.quantity, line.amount_minor,
                          line.quantity * line.amount_minor) for number, line in enumerate(invoice.lines)]
    lines += [_stay(hotel) for hotel in invoice.hotels]
    result.sections = [_table(lines, "PKR")]
    subtotal = invoice.items_total
    total = subtotal - invoice.discount_minor + invoice.tax_minor
    due = total if invoice.amount_due_minor is None else invoice.amount_due_minor
    if invoice.discount_minor or invoice.tax_minor:
        result.rows.append(("Subtotal", money(subtotal, "PKR")))
    if invoice.discount_minor:
        result.rows.append(("Discount", f"– {money(invoice.discount_minor, 'PKR')}"))
    if invoice.tax_minor:
        result.rows.append(("Tax", money(invoice.tax_minor, "PKR")))
    if total - due > 0:  # "Amount due" alone says the total when nothing was received
        result.rows.append(("Total", money(total, "PKR")))
        result.rows.append(("Amount received", money(total - due, "PKR")))
    result.bar = ("Amount due", money(due, "PKR"))
    result.terms_heading, result.terms = "Terms & conditions", [_PNR_TERMS, _GENERATED]
    _stamp(result, total - due, total)
    return result


def _booking_lines(booking: base.Itinerary) -> list[Line]:
    """One line per passenger type and fare (qty = passengers). When not every passenger has a stored fare, the booking's
    total is one line."""
    route = _route(booking.segments)
    ticket = f"Air ticket ({route})" if route else "Air ticket"

    def who(t) -> str:
        facts = [_name(t), f"Passport {t.passport}" if t.passport else "",
                 f"Ticket {t.ticket_number}" if t.ticket_number and booking.state == "issued" else ""]
        return " · ".join(part for part in facts if part)

    if not booking.travelers or any(t.fare_minor is None for t in booking.travelers):
        total = booking.total_minor or 0
        return [(ticket, [who(t) for t in booking.travelers], 1, total, total)]
    groups: dict[tuple[str, int], list] = {}
    for t in booking.travelers:
        groups.setdefault((t.passenger_type, t.fare_minor), []).append(t)
    lines = []
    for (kind, fare), people in groups.items():
        label = f"Air ticket · {base.TYPE_LABEL.get(kind, kind)}"
        lines.append((f"{label} ({route})" if route else label, [who(t) for t in people], len(people), fare, fare * len(people)))
    return lines


def from_booking(booking: base.Itinerary, brand, now: datetime) -> Document:
    """An agency's sale invoice of a booking (app.services.itinerary_pdf.document_for)."""
    currency = booking.currency or "PKR"
    meta = [[("Booking", booking.reference)]]
    if booking.pnr:
        meta.append([("PNR", booking.pnr)])
    meta.append([("Date", common.day((booking.created_at or now).astimezone(base.PKT)))])
    result = Document("INVOICE", brand, meta, title=f"{brand.name} {booking.reference}".strip(), style="q")
    if booking.customer:
        result.boxes = [Box("Bill to", booking.customer)]
    lines = _booking_lines(booking)
    flights = _flight_line(booking.segments)
    if flights:
        description, sub, quantity, rate, amount = lines[0]
        lines[0] = (description, [flights, *sub], quantity, rate, amount)
    result.sections = [_table(lines, currency)]
    total, paid = booking.total_minor or 0, booking.paid_minor or 0
    result.rows = [("Total", money(total, currency)), ("Amount received", money(paid, currency))]
    if booking.card_fee_minor:
        result.rows.append(("Card fee paid", money(booking.card_fee_minor, currency)))
    result.bar = ("Amount due", money(max(total - paid, 0), currency))
    result.terms_heading = "Terms & conditions"
    result.terms = [*([booking.fare_note] if booking.fare_note else []), *booking.terms, _GENERATED, "It does not include tax details."]
    _stamp(result, paid, total, booking.state == "issued")
    return result
