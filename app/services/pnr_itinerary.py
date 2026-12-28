"""The itinerary PDF / PNG of a converted PNR (travelian#475): the booking itinerary's document with only
what the pasted text holds. No status, fare or passport: there is no booking behind it. An agency's print carries only the
agency's own name, logo and contact details."""

from __future__ import annotations

from datetime import datetime

from app.schemas.pnr_converter import PnrConversion
from app.services import itinerary_pdf as base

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


def render(doc: base.Itinerary, now: datetime, format: str) -> bytes:
    draw = base.render_png if format == "png" else base.render
    return draw(doc, now)
