"""The customer page of one booking (PNR gap): a read-only page with no sign-in, opened by a link the agency (or Travelian)
made. The token is random, only its SHA-256 is stored, and it works until it is turned off or 30 days after the last travel
date.

The page and its document are built from the booking as an agency sees it (no supplier names, cost, margin or supplier PNR),
minus passport and ID numbers, dates of birth, contact details and every amount. Nothing here changes a booking.

Hotel bookings show the stay only: both suppliers' vouchers carry the supplier's name.
"""

from __future__ import annotations

import base64
import hashlib
import secrets
from dataclasses import replace as changed
from datetime import date, datetime, time, timedelta, timezone

from app.core.config import settings
from app.core.field_visibility import NONE
from app.core.titles import title_text
from app.db import agencies, agency_logos, booking_people, bookings, customer_links, hotel_bookings as hotel_store
from app.schemas.customer_links import PublicTrip, TripBrand, TripFlight, TripHotel, TripPassenger
from app.documents import itinerary
from app.services import admin_bookings, baggage, flight_words, itinerary_pdf
from app.services.group_ticketing_status import ticketing_status

DAYS_AFTER_TRAVEL = 30
PASSENGER_TYPE = {"ADT": "Adult", "CHD": "Child", "INF": "Infant"}


class NotShareable(Exception):
    """Why no link can be made, in words for the person asking."""


def new_token() -> str:
    return secrets.token_urlsafe(32)  # 256 bits


def token_hash(token: str) -> str:
    return hashlib.sha256(token.encode("utf-8", "replace")).hexdigest()


def page_url(token: str) -> str:
    # After '#': browsers never send that part to a server or in a Referer header, so the token stays out of access logs.
    return f"{settings.public_site_url.rstrip('/')}/trip#{token}"


def _legs(booking) -> list[dict]:
    return [leg for leg in booking.itinerary or [] if isinstance(leg, dict)]


def _last_travel_date(booking) -> date | None:
    if booking.product == "hotel":
        stored = hotel_store.read(booking.booking_id)
        return stored.stay.check_out if stored else None
    days = []
    for leg in _legs(booking):
        for key in ("departure_local", "arrival_local"):
            try:
                days.append(date.fromisoformat(str(leg.get(key) or "")[:10]))
            except ValueError:
                pass
    return max(days, default=None)


def expiry_for(booking, now: datetime) -> datetime:
    """The end of the 30th day after the last travel date (Pakistan time)."""
    last = _last_travel_date(booking)
    if last is None:
        raise NotShareable("This booking has no travel dates saved, so there is nothing to show a customer.")
    expires = datetime.combine(last + timedelta(days=DAYS_AFTER_TRAVEL + 1), time(), itinerary_pdf.PKT).astimezone(timezone.utc)
    if expires <= now:
        raise NotShareable(f"This trip ended more than {DAYS_AFTER_TRAVEL} days ago.")
    return expires


def create(booking, booking_id: str, user_id: str, now: datetime) -> tuple[str, datetime]:
    """A new link for the booking; the one before stops working."""
    expires = expiry_for(booking, now)
    token = new_token()
    customer_links.replace(booking_id, token_hash(token), user_id, now, expires)
    return page_url(token), expires


def booking_for_token(token: str, now: datetime):
    """The booking a token opens, or None."""
    if not token or len(token) > 100:
        return None
    reference = customer_links.booking_for(token_hash(token), now)
    booking = bookings.read_booking(reference) if reference else None
    if booking is None or not admin_bookings.visible_to(booking, NONE):
        return None
    return booking


def _agency_of(booking) -> str | None:
    found = customer_links.booking_ids(booking.booking_id)
    return found[1] if found else booking.agency_id


def _brand(agency_id: str | None) -> TripBrand:
    if not agency_id:
        own = itinerary_pdf._travelian()
        return TripBrand(agency=False, name=own["name"], phone=own["phone"], email=own["email"], website=own["website"])
    with agencies.application_engine().begin() as connection:
        from sqlalchemy import text

        row = connection.execute(text("SELECT name, contact_phone, contact_email, website FROM agencies WHERE id = :id"),
                                 {"id": agency_id}).one_or_none()
    logo = agency_logos.get(agency_id)
    return TripBrand(
        agency=True, name=row.name if row else "", phone=row.contact_phone or None if row else None,
        email=row.contact_email or None if row else None, website=row.website or None if row else None,
        logo=f"data:{logo[0]};base64,{base64.b64encode(logo[1]).decode('ascii')}" if logo else None)


def _paid(people) -> int:
    return sum(payment.amount_minor for payment in people.payments) if people else 0


def _document(booking, people):
    """The booking's itinerary / e-ticket data with nothing a customer link may not carry, or None when it can't be printed
    (hotels; a group booking that isn't Ticketed yet)."""
    if booking.product == "hotel":
        return None
    pnr = admin_bookings.visible_pnr(booking, NONE)
    if booking.product == "group":
        if ticketing_status(booking.status, booking.ticket_status, booking.final_pnr, _paid(people) >= (booking.total_minor or 0)) != "ticketed":
            return None
        pnr = booking.final_pnr
    document = itinerary_pdf.document_for(booking, people, pnr=pnr, show_fare=False)
    document.travelers = [changed(t, passport=None, fare_minor=None, ticket_number=t.ticket_number if document.state == "issued" else None)
                          for t in document.travelers]
    document.show_passport = False
    document.customer = None
    document.total_minor, document.fare_split, document.card_fee_minor = None, None, 0
    # total_minor is gone, so "paid in full" has to be said here or the print would read "On hold".
    if booking.total_minor and (document.paid_minor or 0) >= booking.total_minor:
        document.payment_status = "paid"
    document.paid_minor = None
    return document


def _flight(segment: dict, product: str) -> TripFlight:
    code, airline, number = itinerary_pdf.airline_of(segment)
    origin, destination = (segment.get("origin") or "").upper(), (segment.get("destination") or "").upper()
    leg = segment.get("leg")
    leg = leg if isinstance(leg, int) and leg > 0 else None
    cabin = segment.get("cabin")
    words = lambda value: str(value) if value else None  # noqa: E731
    return TripFlight(
        direction=None if leg else "return" if segment.get("direction") == "return" else "outbound", leg=leg,
        airline_code=code, airline_name=airline or None, flight_number=number, origin=origin, destination=destination,
        origin_city=itinerary_pdf.city(origin) or None, destination_city=itinerary_pdf.city(destination) or None,
        departure_local=words(segment.get("departure_local")), arrival_local=words(segment.get("arrival_local")),
        departure_terminal=words(segment.get("departure_terminal")), arrival_terminal=words(segment.get("arrival_terminal")),
        duration=flight_words.duration(segment.get("duration_minutes")) or None, stops=flight_words.stops(segment) or None,
        cabin=str(cabin).replace("_", " ").title() if cabin else None,
        baggage=baggage.of_segment(segment).short(), meal=itinerary_pdf.meal(segment.get("meal")))


def _hotel_status(booking, stored) -> str:
    from app.services import hotel_bookings

    if booking.status in ("cancelled", "expired"):
        return booking.status.title()
    return {"confirmed": "Confirmed", "processing": "Processing", "failed": "Not confirmed", "requested": "Request received",
            "pending_payment": "Pending payment"}[hotel_bookings._view_status(stored)]


def view(booking, now: datetime) -> PublicTrip:
    people = booking_people.read(booking.booking_id)
    brand = _brand(_agency_of(booking))
    travelers = people.travelers if people else []
    passengers = [TripPassenger(
        name=" ".join(part for part in (title_text(t.title), t.first_name, t.last_name) if part),
        type=PASSENGER_TYPE.get(t.passenger_type, "Adult")) for t in travelers]
    if booking.product == "hotel":
        stored = hotel_store.read(booking.booking_id)
        stay = stored.stay if stored else None
        if not passengers and stay:
            passengers = [TripPassenger(name=" ".join(filter(None, (g.get("first_name"), g.get("last_name")))), type="Adult")
                          for room in stay.rooms for g in room.get("guests") or []]
        return PublicTrip(
            brand=brand, reference=booking.booking_id, status=_hotel_status(booking, stored) if stored else "Not active",
            passengers=passengers,
            hotel=TripHotel(name=stay.hotel_name, address=stay.address, city=stay.city, check_in=stay.check_in, check_out=stay.check_out,
                            nights=stay.nights, room=stay.room_name or None, board=stay.board or None, rooms=max(len(stay.rooms), 1))
            if stay else None)

    full = itinerary_pdf.document_for(booking, people, pnr=None)
    document = _document(booking, people)
    if full.state == "issued":
        passengers = [p.model_copy(update={"ticket_number": t.ticket_number}) for p, t in zip(passengers, travelers)]
    pnr = document.pnr if document else admin_bookings.visible_pnr(booking, NONE)
    return PublicTrip(
        brand=brand, reference=booking.booking_id, pnr=pnr, status=itinerary.status(full, now)[0],
        flights=[_flight(segment, booking.product) for segment in _legs(booking)], passengers=passengers,
        document=None if document is None or not document.segments else "eticket" if document.state == "issued" else "itinerary")


def printable(booking, format: str, now: datetime) -> tuple[bytes, str, str] | None:
    """(file, media type, file name) of the itinerary / e-ticket, or None when there is none to give."""
    document = _document(booking, booking_people.read(booking.booking_id))
    if document is None or not document.segments:
        return None
    agency = _agency_of(booking)
    if agency:
        itinerary_pdf.brand_for_agency(document, agency)
    draw = itinerary_pdf.render_png if format == "png" else itinerary_pdf.render
    name = "eticket" if document.state == "issued" else "itinerary"
    return draw(document, now), "image/png" if format == "png" else "application/pdf", f"{name}.{format}"
