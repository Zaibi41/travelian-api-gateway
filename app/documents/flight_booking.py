"""The flight booking print (travelian#560; docs/design/documents/flight-booking/ in the website repo): a flight booked
and not yet ticketed, printed by the admin or an agency. Same flight tables as the quotation. No ticket numbers, and on an
agency's print never what the agency pays Travelian."""

from __future__ import annotations

from datetime import datetime

from fastapi import HTTPException
from sqlalchemy.exc import SQLAlchemyError

from app.core.titles import title_text
from app.documents import common, flight_quotation
from app.documents.common import money
from app.documents.model import Cell, Column, Document, Section
from app.services import baggage, itinerary_pdf as base

_TERMS = ("Fares may change until the ticket is issued.",
          "An unpaid booking may be cancelled after its expiry time.",
          "Passenger names must match the passport.",
          "Cancellation and change charges apply as per airline policy.",
          "Departure and arrival times are local times.")
_TYPES = {"ADT": "Adult", "CHD": "Child", "INF": "Infant"}


def _when(value: datetime | None) -> str:
    if not value:
        return ""
    local = value.astimezone(base.PKT)
    return f"{common.day(local)}, {local:%H:%M}"


def _title(code: str | None) -> str:
    title = title_text(code) or ""
    if title.lower() in ("mstr", "mast"):
        return "Master"
    return f"{title}." if title in ("Mr", "Mrs", "Ms") else title


def _document_number(traveler: base.Traveler) -> str:
    """Masked: AB•••4567 for a passport, 35•••••••••00 for an ID card."""
    from app.documents.itinerary import mask

    if traveler.passport:
        return mask(traveler.passport)
    card = (traveler.id_card or "").strip()
    return f"{card[:2]}{'•' * (len(card) - 4)}{card[-2:]}" if len(card) > 4 else "•••" if card else ""


def _passengers(doc: base.Itinerary) -> Section:
    rows = [[Cell(" ".join(part for part in (_title(t.title), t.first_name, t.last_name) if part), strong=True),
             Cell(_TYPES.get(t.passenger_type, t.passenger_type)), Cell(_document_number(t) if doc.show_passport else "")]
            for t in doc.travelers] or [[Cell("Travelers not recorded"), Cell(), Cell()]]
    return Section([Column("Passenger"), Column("Type"), Column("Passport / ID card no.")], rows, "Passengers").trimmed()


def _fare_rows(doc: base.Itinerary) -> list[tuple[str, int, int]]:
    """(description, passengers, amount) of the booking's own selling price, a row per type when every passenger has one."""
    priced = [t for t in doc.travelers if t.fare_minor is not None]
    if priced and len(priced) == len(doc.travelers) and sum(t.fare_minor for t in priced) == doc.total_minor:
        rows = []
        for code, label in _TYPES.items():
            amounts = [t.fare_minor for t in priced if t.passenger_type == code]
            if amounts:
                rows.append((label, len(amounts), sum(amounts)))
        return rows
    return [("Air fare", len(doc.travelers), doc.total_minor)]


def _fare(doc: base.Itinerary, result: Document) -> None:
    if not doc.show_fare:
        return
    if doc.agency_name:  # the agency's customer price (from its quotation), or no fare at all: never Travelian's price to it
        if not doc.customer_fare:
            return
        currency, rows, total = doc.customer_fare
    else:
        if doc.total_minor is None:
            return
        currency, rows, total = doc.currency, _fare_rows(doc), doc.total_minor
    cells = [[Cell(label), Cell(str(count) if count else ""),
              Cell(money(round(amount / count), currency) if count and label != "Air fare" else ""), Cell(money(amount, currency))]
             for label, count, amount in rows]
    result.sections.append(Section([Column("Description"), Column("Pax", "r"), Column("Fare / pax", "r"), Column("Amount", "r")],
                                   cells, "Air fares"))
    result.bar = ("Total price", money(total, currency))
    if not doc.agency_name:
        paid = doc.paid_minor or 0
        result.paid_line = [("Paid", money(paid, currency)), ("Due", money(max(total - paid, 0), currency))]
        if doc.card_fee_minor:
            result.paid_line.append(("Card fee paid", money(doc.card_fee_minor, currency)))


def quoted_fare(reference: str, agency_id: str) -> tuple | None:
    """What the agency's customer was quoted for this booking: (currency, rows, total), or None without a quotation."""
    from app.db import quotations

    try:
        quotation = quotations.of_booking(reference, agency_id)
    except (SQLAlchemyError, HTTPException):  # no fare is printed rather than no booking
        return None
    if quotation is None or quotation.package:
        return None
    rows = flight_quotation.fare_rows(quotation)
    if sum(amount for _, _, amount in rows) != quotation.total_minor:  # discount, tax or other lines: one row, the total
        rows = [("Air fare", sum(count for _, count, _ in rows), quotation.total_minor)]
    return quotation.currency, rows, quotation.total_minor


def document(doc: base.Itinerary, now: datetime) -> Document:
    brand = doc.brand or common.brand(None)
    result = Document("FLIGHT BOOKING", brand, [[("Booking ref", doc.reference)]], title=f"{brand.name} {doc.reference}".strip(),
                      style="q fq fquote fbook", logo_only=True, flow_footer=True, prepared_label="TO")
    # Who made the booking, under the footer's blue line: the user and the company (the agency, or Travelian for staff and website).
    result.signature = " · ".join(part for part in (doc.booked_by, doc.agency_name or doc.booked_company or "Travelian Private Limited") if part)
    state = doc.state
    band = [("PNR", doc.pnr or "", False), ("Booked on", _when(doc.created_at), False),
            ("Booking expires", _when(doc.hold_expires_at) if state == "hold" or doc.booking_status == "expired" else "", True)]
    result.band = [item for item in band if item[1]]
    if state == "closed":  # an expired booking carries no banner (travelian#422); a cancelled one says so
        if doc.booking_status == "cancelled":
            result.alert = "This booking is cancelled."
        elif doc.booking_status != "expired":
            result.alert = "This booking is not active."
    pay = ""
    if state == "paid":
        pay = "Payment received; the ticket is not issued yet."
    elif state == "hold" and doc.hold_expires_at and doc.hold_expires_at > now:
        pay = "Please pay before the booking expires (Pakistan time)."
    result.warning = ("This is not a ticket.", pay)
    if doc.customer or doc.customer_phone:
        result.prepared = (doc.customer or "", doc.customer_phone or "")
    cabin = str(next((s.get("cabin") for s in doc.segments if s.get("cabin")), "") or "")
    result.sections = flight_quotation.sections(common.with_durations(doc.segments), cabin,
                                                lambda flight: flight_quotation.bags_cell(baggage.of_segment(flight)))
    if len(result.sections) == 1:  # one journey: nothing to tell apart
        result.sections[0].heading = result.sections[0].heading.removeprefix("Outbound · ")
    if not doc.segments:
        result.notes.append(("Flights", ["Flight details were not recorded for this booking."]))
    result.sections.append(_passengers(doc))
    _fare(doc, result)
    result.terms_heading, result.bullets = "Terms & conditions", True
    result.terms = [*doc.terms, *_TERMS]
    return result
