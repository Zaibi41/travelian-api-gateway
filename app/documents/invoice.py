"""An invoice as a document: of a converted PNR (the amounts the agent typed), or an agency's sale invoice for a booking.
Never printed: supplier names, supplier cost or markup."""

from __future__ import annotations

from datetime import datetime

from app.documents import common
from app.documents.common import money
from app.documents.model import Box, Cell, Column, Document, Section
from app.services import baggage, itinerary_pdf as base

_GENERATED = "This is a computer-generated invoice."


def _stamp(document: Document, paid: int, total: int, ticketed: bool = False) -> None:
    if ticketed or paid >= total:
        document.stamp = "CONFIRMED"
    else:
        document.stamp, document.stamp_warning = ("PARTLY PAID" if paid > 0 else "UNPAID"), True


def _lines(columns: list[Column], rows: list[list[Cell]], heading: str | None = None) -> Section:
    return Section(columns, rows, heading).trimmed()


def from_pnr(invoice, conversion, travelers: list, brand, accounts: list, now: datetime, pnr: str | None) -> Document:
    """invoice: app.schemas.pnr_converter.PnrInvoice. accounts: the bank accounts customers pay into (Travelian's only)."""
    meta = [[("Invoice", invoice.invoice_number)]]
    if pnr:
        meta.append([("PNR", pnr)])
    meta.append([("Date", common.day(now.astimezone(base.PKT)))])
    result = Document("INVOICE", brand, meta, title=f"{brand.name} invoice {invoice.invoice_number}".strip())
    details = [line.strip() for line in (invoice.bill_to_details or "").split("\n") if line.strip()]
    result.boxes = [Box("Bill to", invoice.bill_to_name.strip(), details)]
    if accounts:
        result.side_boxes = [
            Box("Bank account details", lines=[" · ".join(part for part in (
                account.bank_name, account.account_title,
                f"Account {account.account_number}" if account.account_number else None,
                f"IBAN {account.iban}" if account.iban else None) if part) for account in accounts]),
            Box("Payment details", lines=[f"Bank transfer · Ref {invoice.invoice_number}"])]
    if travelers:
        rows = [[Cell(str(i)), Cell(" ".join(part for part in (base.title_text(t.title), t.first_name, t.last_name) if part)),
                 Cell(base.TYPE_LABEL[t.passenger_type])] for i, t in enumerate(travelers, 1)]
        result.sections.append(_lines([Column("#", "c", "narrow"), Column("Name"), Column("Type")], rows, "Passengers"))
    segments = [{"origin": f.origin.code, "destination": f.destination.code, "departure_local": f.departure_local,
                 "arrival_local": f.arrival_local, "airline_code": f.airline_code, "airline_name": f.airline_name,
                 "flight_number": f"{f.airline_code}{f.flight_number}", "duration_minutes": f.duration_minutes} for f in conversion.flights]
    rows = [[common.airline_cell(s), common.airport_cell(s["origin"], s["departure_local"]),
             common.airport_cell(s["destination"], s["arrival_local"]), Cell(common.span(s["duration_minutes"])), Cell()] for s in segments]
    if rows:
        result.sections.append(common.flight_section("Flights", rows))
    hotels = common.hotel_section([{"kind": "hotel", **hotel.model_dump(mode="json")} for hotel in invoice.hotels], "PKR")
    if hotels:
        result.sections.append(hotels)
    result.sections.append(_lines(
        [Column("#", "c", "narrow"), Column("Description"), Column("Amount", "r")],
        [[Cell(str(i)), Cell(line.description), Cell(money(line.amount_minor, "PKR"))] for i, line in enumerate(invoice.lines, 1)]))
    subtotal = invoice.items_total
    total = subtotal - invoice.discount_minor + invoice.tax_minor
    due = total if invoice.amount_due_minor is None else invoice.amount_due_minor
    if invoice.discount_minor or invoice.tax_minor:
        result.rows.append(("Subtotal", money(subtotal, "PKR")))
    if invoice.discount_minor:
        result.rows.append(("Discount", f"– {money(invoice.discount_minor, 'PKR')}"))
    if invoice.tax_minor:
        result.rows.append(("Tax", money(invoice.tax_minor, "PKR")))
    result.rows.append(("Total", money(total, "PKR")))
    if total - due > 0:
        result.rows.append(("Amount received", money(total - due, "PKR")))
    result.bar = ("Amount due", money(due, "PKR"))
    result.terms_heading, result.terms = "Terms & conditions", [_GENERATED]
    _stamp(result, total - due, total)
    return result


def from_booking(booking: base.Itinerary, brand, now: datetime) -> Document:
    """An agency's sale invoice of a booking (app.services.itinerary_pdf.document_for)."""
    currency = booking.currency or "PKR"
    meta = [[("Booking", booking.reference)]]
    if booking.pnr:
        meta.append([("PNR", booking.pnr)])
    meta.append([("Date", common.day(booking.created_at.astimezone(base.PKT)))] if booking.created_at else
                [("Date", common.day(now.astimezone(base.PKT)))])
    result = Document("INVOICE", brand, meta, title=f"{brand.name} {booking.reference}".strip())
    if booking.customer:
        result.boxes = [Box("Bill to", booking.customer)]
    rows = []
    for index, t in enumerate(booking.travelers, 1):
        name = " ".join(part for part in (base.title_text(t.title), t.first_name, t.last_name) if part)
        facts = [base.TYPE_LABEL.get(t.passenger_type, t.passenger_type), f"Passport {t.passport}" if t.passport else "",
                 f"Ticket {t.ticket_number}" if t.ticket_number and booking.state == "issued" else ""]
        fare = money(t.fare_minor, currency) if t.fare_minor is not None else ""
        rows.append([Cell(str(index)), Cell(name, [" · ".join(part for part in facts if part)], strong=True),
                     Cell("1" if fare else ""), Cell(fare), Cell(fare)])
    if rows:
        result.sections.append(_lines([Column("#", "c", "narrow"), Column("Description"), Column("Qty", "c"), Column("Rate", "r"),
                                       Column("Amount", "r")], rows))
    status = {"issued": "Ticketed", "paid": "Confirmed, not ticketed", "hold": "On hold"}.get(booking.state) or booking.booking_status.replace("_", " ").capitalize()
    flights = []
    for segment in booking.segments:
        meal = base.meal(segment.get("meal")) if segment.get("meal") is not None else ""
        extras = " · ".join(part for part in (status, baggage.of_segment(segment).short(), meal) if part)
        flights.append([common.airline_cell(segment),
                        common.airport_cell(segment.get("origin"), segment.get("departure_local"), segment.get("departure_terminal")),
                        common.airport_cell(segment.get("destination"), segment.get("arrival_local"), segment.get("arrival_terminal")),
                        Cell(common.span(segment.get("duration_minutes"))),
                        Cell(segment.get("cabin") or "", [extras])])
    result.sections += common.flight_sections(booking.segments, flights)
    total, paid = booking.total_minor or 0, booking.paid_minor or 0
    result.rows = [("Total", money(total, currency)), ("Amount received", money(paid, currency))]
    if booking.card_fee_minor:
        result.rows.append(("Card fee paid", money(booking.card_fee_minor, currency)))
    result.bar = ("Amount due", money(max(total - paid, 0), currency))
    result.terms_heading = "Terms & conditions"
    result.terms = [*([booking.fare_note] if booking.fare_note else []), *booking.terms, _GENERATED, "It does not include tax details."]
    _stamp(result, paid, total, booking.state == "issued")
    return result
