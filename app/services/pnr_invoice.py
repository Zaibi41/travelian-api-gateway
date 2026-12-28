"""The invoice PDF of a converted PNR: the itinerary print's letterhead and footer (itinerary_print), who it is billed to,
the passengers, the flights and the amounts the agent typed. A document only. No tax lines."""

from __future__ import annotations

from datetime import datetime

from reportlab.platypus import KeepTogether, Spacer, Table, TableStyle

from app.schemas.pnr_converter import PnrConversion, PnrInvoice
from app.services import itinerary_pdf as base
from app.services import itinerary_print as layout
from app.services.email_templates import pkt


def travelian_accounts() -> list:
    """Travelian's bank accounts as the checkout shows them, those with a number or IBAN to print."""
    from app.services import public_booking

    return [account for account in public_booking.bank_accounts() if account.account_number or account.iban]


def _table(head: list[str], rows: list[list[str]], shares: list[float], width: float, right: int | None = None) -> Table:
    def cell(column: int, value: str, **style):
        return layout._p(value, align=layout.TA_RIGHT if column == right else base.TA_LEFT, **style)

    cells = [[cell(column, value, bold=True, color=layout.colors.white) for column, value in enumerate(head)]]
    cells += [[cell(column, value) for column, value in enumerate(row)] for row in rows]
    table = Table(cells, colWidths=[width * share for share in shares], repeatRows=1)
    table.setStyle(TableStyle([("BACKGROUND", (0, 0), (-1, 0), layout.NAVY), ("BOX", (0, 1), (-1, -1), 0.8, layout.LINE),
                               ("LINEBELOW", (0, 1), (-1, -1), 0.8, layout.LINE), ("VALIGN", (0, 0), (-1, -1), "TOP"),
                               ("LEFTPADDING", (0, 0), (-1, -1), 9), ("TOPPADDING", (0, 0), (-1, -1), 5),
                               ("BOTTOMPADDING", (0, 0), (-1, -1), 6)]))
    return table


def _section(title: str, content) -> list:
    return [Spacer(1, 12), layout._p(title, bold=True, color=layout.NAVY), Spacer(1, 4), content]


def _when(local: str | None) -> str:
    if not local:
        return "-"
    moment = datetime.fromisoformat(local)
    return f"{moment:%d %b %Y, %H:%M}"


def _totals(invoice: PnrInvoice, width: float) -> Table:
    subtotal = sum(line.amount_minor for line in invoice.lines)
    total = subtotal - invoice.discount_minor
    due = total if invoice.amount_due_minor is None else invoice.amount_due_minor
    rows = [("Subtotal", subtotal, False)] if invoice.discount_minor else []
    rows += [("Discount", invoice.discount_minor, False)] if invoice.discount_minor else []
    rows += [("Total", total, False), ("Amount due", due, True)]
    cells = [[layout._p(label, bold=strong, align=layout.TA_RIGHT),
              layout._p(base.money(value, "PKR"), size=13.5 if strong else 9.75, bold=strong, color=layout.NAVY, align=layout.TA_RIGHT)]
             for label, value, strong in rows]
    return layout._flat([["", layout._flat(cells, [width * 0.2, width * 0.25], [("BOTTOMPADDING", (0, 0), (-1, -1), 4)])]],
                        [width * 0.55, width * 0.45])


def _story(invoice: PnrInvoice, conversion: PnrConversion, accounts: list):
    def story(doc: base.Itinerary, now: datetime, width: float) -> list:
        left = [layout._p("Invoice", size=19.5, bold=True, color=layout.NAVY), layout._p(f"Date {pkt(now)}", color=layout.MUTED)]
        right = [layout._p("Invoice number", size=9, color=layout.MUTED, align=layout.TA_RIGHT),
                 layout._p(invoice.invoice_number, size=13.5, bold=True, color=layout.NAVY, align=layout.TA_RIGHT)]
        if doc.pnr:
            right.append(layout._p(f"PNR {doc.pnr}", color=layout.MUTED, align=layout.TA_RIGHT))
        out = [layout._header(doc, width), Spacer(1, 15),
               layout._flat([[left, right]], [width * 0.55, width * 0.45], [("VALIGN", (0, 0), (-1, -1), "BOTTOM")]),
               Spacer(1, 12), layout._p("Bill to", bold=True, color=layout.NAVY), layout._p(invoice.bill_to_name.strip(), bold=True)]
        out += [layout._p(line) for line in (invoice.bill_to_details or "").split("\n") if line.strip()]
        if doc.travelers:
            names = [[" ".join(part for part in (layout.title_text(person.title), person.first_name) if part),
                      base.TYPE_LABEL[person.passenger_type]] for person in doc.travelers]
            out += _section("Passengers", _table(["Name", "Type"], names, [0.75, 0.25], width))
        flights = [[f"{flight.airline_name or flight.airline_code} {flight.airline_code} {flight.flight_number}",
                    f"{flight.origin.city or flight.origin.code} ({flight.origin.code}) to "
                    f"{flight.destination.city or flight.destination.code} ({flight.destination.code})",
                    _when(flight.departure_local), _when(flight.arrival_local)] for flight in conversion.flights]
        out += _section("Flights", _table(["Flight", "Route", "Departure", "Arrival"], flights, [0.24, 0.36, 0.2, 0.2], width))
        items = [[line.description, base.money(line.amount_minor, "PKR")] for line in invoice.lines]
        out += _section("Items", _table(["Description", "Amount"], items, [0.75, 0.25], width, right=1))
        out += [Spacer(1, 8), KeepTogether([_totals(invoice, width)])]
        if accounts:
            lines = [" · ".join(part for part in (
                account.bank_name, account.account_title,
                f"Account {account.account_number}" if account.account_number else None,
                f"IBAN {account.iban}" if account.iban else None) if part) for account in accounts]
            out += [Spacer(1, 15), KeepTogether([layout._soft_box("Bank details", lines, width)])]
        return out

    return story


def render(doc: base.Itinerary, conversion: PnrConversion, invoice: PnrInvoice, accounts: list, now: datetime) -> bytes:
    doc.kind, doc.reference = "pnr_invoice", invoice.invoice_number
    return layout.render(doc, now, story=_story(invoice, conversion, accounts), subject="Invoice")
