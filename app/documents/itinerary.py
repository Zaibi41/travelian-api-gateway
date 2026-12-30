"""A flight itinerary / e-ticket as a document: a booking's (Flights and Group Ticketing) or a converted PNR's.

Passport numbers are masked (AB•••4567) and ticket numbers print only once issued. Nothing is shown that the booking
doesn't carry: no meal when it is unknown, no duration or stops unless stored, base fare and taxes only when the booking
kept the airline's split. Never a supplier name or cost."""

from __future__ import annotations

from datetime import datetime

from app.core.titles import title_text
from app.documents import common
from app.documents.common import money
from app.documents.model import Box, Cell, Document
from app.services import baggage, flight_words, itinerary_pdf as base
from app.services.email_templates import pkt

#: Wording from the approved design; the owner still has to confirm it.
IMPORTANT = ("Carry a valid passport and visa for your destination.",
             "Arrive at the airport at least 3 hours before departure.",
             "Flight times are local to each airport.")


def mask(number: str) -> str:
    """'AB1234567' -> 'AB•••4567'; a short number keeps less."""
    value = number.strip()
    if len(value) > 6:
        return f"{value[:2]}•••{value[-4:]}"
    return f"{value[:1]}•••{value[-2:]}" if len(value) > 3 else "•••"


def status(doc: base.Itinerary, now: datetime) -> tuple[str, str]:
    """(word, the pay-before time under it)."""
    state = doc.state
    if state == "issued":
        return "Ticketed", ""
    if state == "closed":
        return {"cancelled": "Cancelled", "expired": "Expired"}.get(doc.booking_status, "Not active"), ""
    if state == "paid":
        return "Paid, ticket pending", ""
    if doc.booking_status == "requested":
        return "Request received", ""
    live = doc.hold_expires_at and doc.hold_expires_at > now
    return "On hold", pkt(doc.hold_expires_at) if live else ""


def _rows(segments: list[dict]) -> list[list[Cell]]:
    rows = []
    for segment in segments:
        ends = []
        for place, when, terminal in (("origin", "departure_local", "departure_terminal"),
                                      ("destination", "arrival_local", "arrival_terminal")):
            cell = common.airport_cell(segment.get(place), segment.get(when), segment.get(terminal), split=True)
            if not cell.lead:
                cell.main = f"Time not provided · {cell.main}" if cell.main else "Time not provided"
            ends.append(cell)
        duration = flight_words.duration(segment.get("duration_minutes"))
        stops = flight_words.stops(segment)
        stops = "" if stops == "Non-stop" else stops
        cabin = str(segment.get("cabin") or "").replace("_", " ").title()
        extras = []
        if "baggage" in segment or cabin:
            extras.append(f"Baggage: {baggage.of_segment(segment).short()}")
        meal = base.meal(segment.get("meal"))
        if meal != "Meal info not available":
            extras.append(meal)
        rows.append([common.airline_cell(segment), *ends,
                     Cell(duration, [stops] if stops else []) if duration else Cell(stops or ""),
                     Cell(cabin, extras) if cabin else Cell("", extras)])
    return rows


def _passengers(doc: base.Itinerary) -> Box | None:
    issued = doc.state == "issued"
    lines = []
    for number, traveler in enumerate(doc.travelers, 1):
        name = " ".join(part for part in (title_text(traveler.title), traveler.first_name, traveler.last_name) if part)
        parts = [f"{number}. {name}", base.TYPE_LABEL.get(traveler.passenger_type, traveler.passenger_type)]
        if doc.show_passport and traveler.passport:
            parts.append(f"Passport {mask(traveler.passport)}")
        if issued and traveler.ticket_number:
            parts.append(f"Ticket no. {traveler.ticket_number}")
        lines.append(" · ".join(parts))
    if not lines and doc.kind == "converted":
        return None
    return Box("Passengers", "", lines or ["Travelers not recorded"])


def _fare(doc: base.Itinerary, result: Document) -> None:
    """The booking's own amounts; nothing is estimated."""
    if not doc.show_fare or doc.total_minor is None:
        return
    total, paid = doc.total_minor, doc.paid_minor or 0
    due = max(total - paid, 0)
    if doc.fare_split:
        result.rows = [("Base fare", money(doc.fare_split[0], doc.currency)), ("Taxes and fees", money(doc.fare_split[1], doc.currency))]
    result.bar = ("Total", money(total, doc.currency))
    if paid and due:
        result.after += [("Paid", money(paid, doc.currency), False), ("Due", money(due, doc.currency), True)]
    if doc.card_fee_minor:
        result.after.append(("Card fee paid", money(doc.card_fee_minor, doc.currency), False))


def document(doc: base.Itinerary, now: datetime) -> Document:
    if doc.booking_print and doc.product == "flight" and doc.state != "issued":
        from app.documents import flight_booking

        return flight_booking.document(doc, now)
    brand = doc.brand or common.brand(None)
    converted = doc.kind == "converted"
    meta: list[list[tuple[str, str]]] = []
    if doc.reference and not converted:
        meta.append([("Booking ref", doc.reference)])
    if doc.pnr:
        meta.append([("PNR", doc.pnr)])
    meta.append([("Issued", pkt(now))])
    result = Document("FLIGHT ITINERARY", brand, meta, title=f"{brand.name} {doc.reference}".strip(), style="q")
    passengers = _passengers(doc)
    result.boxes = [passengers] if passengers else []
    if not converted:
        word, pay_before = status(doc, now)
        lines = ["Not ticketed"] if doc.mark_not_ticketed else []
        lines += [f"Pay before {pay_before}"] if pay_before else []
        result.boxes.append(Box("Status", word, lines))
    segments = common.with_durations(doc.segments)
    result.sections = common.flight_sections(segments, _rows(segments), status_column="Class")
    if not doc.segments:
        result.notes.append(("Flights", ["Flight details were not recorded for this booking."]))
    _fare(doc, result)
    if doc.fare_note:
        result.notes.append(("Fare", [doc.fare_note]))
    if doc.terms:
        result.notes.append(("Terms", list(doc.terms)))
    result.notes.append(("Important", [" ".join(IMPORTANT)]))  # one paragraph, as the sample
    return result
