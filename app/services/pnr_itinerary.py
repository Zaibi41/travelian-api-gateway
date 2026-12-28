"""The itinerary PDF / PNG of a converted PNR (travelian#475): the booking itinerary's design (itinerary_print) with only
what the pasted text holds. No status, fare or passport: there is no booking behind it. An agency's print carries only the
agency's own name, logo and contact details."""

from __future__ import annotations

from datetime import datetime

from reportlab.platypus import KeepTogether, Spacer, Table, TableStyle

from app.schemas.pnr_converter import PnrConversion
from app.services import itinerary_pdf as base
from app.services import itinerary_print as layout
from app.services.email_templates import pkt

TYPES = {"adult": "Adult", "child": "Child", "infant": "Infant"}


def _segments(conversion: PnrConversion) -> list[dict]:
    one_way_or_return = conversion.trip_type != "multi_city"
    found = []
    for flight in conversion.flights:
        place = {"direction": "return" if flight.journey == 2 else "outbound"} if one_way_or_return else {"leg": flight.journey}
        found.append({
            "airline_code": flight.airline_code, "airline_name": flight.airline_name,
            "flight_number": f"{flight.airline_code}{flight.flight_number}", "origin": flight.origin.code,
            "destination": flight.destination.code, "departure_local": flight.departure_local,
            "arrival_local": flight.arrival_local, "duration_minutes": flight.duration_minutes, **place})
    return found


def document(conversion: PnrConversion) -> base.Itinerary:
    return base.Itinerary(
        reference=conversion.pnr or "", product="flight", pnr=conversion.pnr, booking_status="converted", issuance_status=None,
        payment_status=None, created_at=None, hold_expires_at=None, currency=None, total_minor=None, paid_minor=None,
        travelers=[base.Traveler({"adult": "ADT", "child": "CHD", "infant": "INF"}[person.type], person.title, person.name, "")
                   for person in conversion.passengers],
        segments=_segments(conversion), show_fare=False, kind="converted")


def _title(doc: base.Itinerary, now: datetime, width: float) -> Table:
    left = [layout._p("Flight itinerary", size=19.5, bold=True, color=layout.NAVY), layout._p(f"Issued {pkt(now)}", color=layout.MUTED)]
    right = [layout._p("Airline PNR", size=9, color=layout.MUTED, align=layout.TA_RIGHT),
             layout._p(doc.pnr, size=13.5, bold=True, color=layout.NAVY, align=layout.TA_RIGHT)] if doc.pnr else ""
    return layout._flat([[left, right]], [width * 0.6, width * 0.4], [("VALIGN", (0, 0), (-1, -1), "BOTTOM")])


def _passengers(doc: base.Itinerary, width: float) -> Table:
    rows = [[layout._p(text, bold=True, color=layout.colors.white) for text in ("Name", "Type")]]
    for traveler in doc.travelers:
        name = " ".join(part for part in (layout.title_text(traveler.title), traveler.first_name) if part)
        rows.append([layout._p(name, bold=True), layout._p(base.TYPE_LABEL[traveler.passenger_type])])
    table = Table(rows, colWidths=[width * 0.75, width * 0.25], repeatRows=1)
    table.setStyle(TableStyle([("BACKGROUND", (0, 0), (-1, 0), layout.NAVY), ("BOX", (0, 1), (-1, -1), 0.8, layout.LINE),
                               ("LINEBELOW", (0, 1), (-1, -1), 0.8, layout.LINE), ("VALIGN", (0, 0), (-1, -1), "MIDDLE"),
                               ("LEFTPADDING", (0, 0), (-1, -1), 9), ("TOPPADDING", (0, 0), (-1, -1), 5),
                               ("BOTTOMPADDING", (0, 0), (-1, -1), 6)]))
    return table


def _story(doc: base.Itinerary, now: datetime, width: float) -> list:
    story = [layout._header(doc, width), Spacer(1, 15), _title(doc, now, width), Spacer(1, 15)]
    story += [layout._flight(segment, width) for segment in doc.segments]
    if doc.travelers:
        story += [Spacer(1, 6), KeepTogether([layout._p("Passengers", bold=True, color=layout.NAVY), Spacer(1, 4), _passengers(doc, width)])]
    story += [Spacer(1, 15), layout._soft_box("Important information", list(layout.IMPORTANT), width)]
    return story


def render(doc: base.Itinerary, now: datetime, format: str) -> bytes:
    draw = layout.render_png if format == "png" else layout.render
    return draw(doc, now, story=_story)
