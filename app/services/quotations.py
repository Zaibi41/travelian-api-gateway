"""Ticket quotations (gateway#101).

A quotation is made from a flight search result: the fares are repriced with the supplier now (the existing reprice, which
also prices them for the caller's own channel: an agency's price, or Travelian's), and what the customer needs is kept:
the flights as shown, the fare, the sender's markup and a valid-until time. Supplier names, supplier cost, margin and
internal ids are never stored or sent. Accepting one repeats the search and the reprice, so a fare that changed is shown
(and must be accepted) before anything is held: the hold itself is the existing flow, run with the returned search_id and
fare_ids. The quotation becomes Accepted only when the booking made from it is recorded (link_booking).
"""

from __future__ import annotations

import functools
import re
import time
import urllib.parse
from datetime import date, datetime, timedelta, timezone

from sqlalchemy.exc import IntegrityError
from starlette.concurrency import run_in_threadpool

from app.core.test_provider import TEST_PROVIDER, is_test_reference
from app.core.agency_user import agency_id_of
from app.core.config import settings
from app.core.field_visibility import BackOfficeUser
from app.db import bookings as booking_store
from app.db import quotations as store
from app.db.quotations import Quotation
from app.schemas.flights import FlightSearchRequest
from app.schemas.live_flights import FlightMoney, FlightSearchView
from app.schemas.quotations import (PublicQuotationView, QuotationAgencyContact, QuoteFlight, QuotationAccepted, QuotationCreate, QuotationPackage, QuotationPreview, QuotationRevise, QuotationShare,
                                    QuotationView, Revalidation, Travelers, Trip)
from app.services import baggage, group_terms, itinerary_pdf, live_flights
from app.services.group_ticketing_view import Party

MAX_VALIDITY = timedelta(days=30)
DEFAULT_VALIDITY = timedelta(hours=24)
#: What of a flight is kept: what the customer is shown. No provider, supplier name, cost or internal reference.
_FLIGHT_KEYS = ("direction", "leg", "origin", "destination", "airline_code", "airline_name", "flight_number", "departure_local",
                "arrival_local", "duration_minutes", "stops", "stop_cities", "layovers", "fare_name", "baggage", "meal", "refundable")


class QuotationError(Exception):
    """code: a stable reason for the page; message: the sentence to show."""

    def __init__(self, status: int, message: str, code: str, **extra):
        super().__init__(message)
        self.status, self.message, self.code, self.extra = status, message, code, extra


def now() -> datetime:
    return datetime.now(timezone.utc)


def _valid_until(value: datetime | None) -> datetime:
    at = now()
    if value is None:
        return at + DEFAULT_VALIDITY
    value = value if value.tzinfo else value.replace(tzinfo=timezone.utc)
    if value <= at:
        raise QuotationError(422, "Choose a valid-until time in the future.", "invalid_valid_until")
    if value > at + MAX_VALIDITY:
        raise QuotationError(422, "A quotation can be valid for 30 days at most.", "invalid_valid_until")
    return value


def in_scope(quotation: Quotation, viewer: BackOfficeUser) -> bool:
    """May this viewer see it at all: an agency user, only their agency's; back office, every quotation."""
    agency = agency_id_of(viewer)
    return agency is None or quotation.agency_id == agency


def can_change(quotation: Quotation, viewer: BackOfficeUser) -> bool:
    """Send, revise and accept need the sender's own price channel: an agency's own, or Travelian's own for back office."""
    return quotation.agency_id == agency_id_of(viewer)


def _flights(refs) -> list[dict]:
    flights = []
    for ref in refs:
        if not ref.segment:
            raise QuotationError(422, "This fare can't be quoted: its flight details are missing. Search again.", "not_quotable")
        flight = {key: ref.segment.get(key) for key in _FLIGHT_KEYS if ref.segment.get(key) is not None}
        if ref.refundable is not None:
            flight["refundable"] = ref.refundable
        if ref.leg and "leg" not in flight:
            flight["leg"] = ref.leg
        flights.append(flight)
    return flights


def is_group(quotation: Quotation) -> bool:
    return quotation.search_request.get("product") == "group"


async def _group_ticket(ticket_id: str, viewer: BackOfficeUser, party: Party):
    """The group fare as this viewer is priced for it, now. Refused when it is gone, not for this viewer, or has too few seats."""
    from app.services import suppliers
    from app.services.flight_pricing_rules import channel_for
    from app.services.group_ticketing import TicketNotFound, fetch_all_group_inventory, find_ticket, ticket_hidden_for
    from app.services.group_ticketing_view import ticket_view

    gone = "This group fare isn't available any more. Search again."
    try:
        ticket = await find_ticket(ticket_id, fetch_all_group_inventory)
    except TicketNotFound as error:
        raise QuotationError(503 if error.status == 503 else 404, gone if error.status != 503 else error.message, "fare_gone") from None
    await suppliers.current()
    if ticket_hidden_for(ticket, viewer):
        raise QuotationError(404, gone, "fare_gone")
    if ticket.remaining is not None and ticket.remaining < party.adults + party.children + party.infants:
        raise QuotationError(409, "There aren't enough seats left on this group fare.", "not_enough_seats")
    view = ticket_view(ticket, viewer.visibility, channel_for(viewer.role), party, agency_id_of(viewer))
    if view.party_total is None:
        raise QuotationError(422, "This group fare has no price for every traveler type quoted. Quote adults only, or choose another fare.",
                             "not_quotable")
    return view


def _group_flights(view) -> list[dict]:
    """What the customer is shown of a group fare: the flights, baggage and meal. Never the supplier, cost or ids."""
    flights = []
    legs = view.legs or []
    codes = [part.strip().upper() for part in (view.sector or "").split("-") if part.strip()]
    for leg in legs:
        origin, destination = leg.origin, leg.destination
        if not (origin and destination) and len(legs) == 1 and len(codes) >= 2:
            origin, destination = origin or codes[0], destination or codes[-1]
        if not (origin and destination):
            continue
        at = lambda day, clock: f"{day}T{clock}" if day and clock else day  # noqa: E731
        flight = {"direction": leg.direction, "origin": origin, "destination": destination, "airline_name": view.airline,
                  "flight_number": leg.flight_number, "departure_local": at(leg.departure_date or view.departure_date, leg.departure_time),
                  "arrival_local": at(leg.arrival_date, leg.arrival_time), "baggage": leg.baggage_label, "meal": leg.meal}
        flights.append({key: value for key, value in flight.items() if value is not None})
    if not flights:
        raise QuotationError(422, "This group fare can't be quoted: its flight details are missing.", "not_quotable")
    return flights


async def _create_group(viewer: BackOfficeUser, body: QuotationCreate) -> Quotation:
    party = Party(adults=body.adults, children=body.children, infants=body.infants)
    view = await _group_ticket(body.group_ticket_id, viewer, party)
    flights = _group_flights(view)
    outbound = next((flight for flight in flights if flight.get("direction") == "outbound"), flights[0])
    back = next((flight for flight in flights if flight.get("direction") == "return"), None)
    day = lambda flight: (flight.get("departure_local") or "")[:10] or None  # noqa: E731
    request = {"product": "group", "origin": outbound["origin"], "destination": outbound["destination"], "departure_date": day(outbound),
               "return_date": day(back) if back else None, "cabin": "economy", "adults": body.adults, "children": body.children,
               "infants": body.infants, "group": {"ticket_id": body.group_ticket_id}}
    if not request["departure_date"]:
        raise QuotationError(422, "This group fare can't be quoted: its departure date is missing.", "not_quotable")
    return await run_in_threadpool(
        store.insert, agency_id=agency_id_of(viewer), user_id=viewer.user_id, customer_name=(body.customer_name or "").strip() or None,
        search_request=request, itinerary=flights, currency=view.party_total.currency, fare_minor=view.party_total.amount_minor,
        markup_minor=body.markup_minor, valid_until=_valid_until(body.valid_until))


#: The fare priced for a preview is kept this long, so the quotation saved from it costs what was previewed and a change of
#: markup doesn't ask the supplier again. (user id, search id, fare ids) -> (until, fare minor units, currency).
PREVIEW_SECONDS = 180
_PREVIEWED: dict[tuple, tuple[float, int, str]] = {}


async def _fare(viewer: BackOfficeUser, body: QuotationCreate) -> tuple[object, list[dict], int, str]:
    """(search session, flights, fare in minor units, currency) of the chosen search fares, priced for the caller."""
    session = live_flights.get_session(body.search_id, viewer.user_id)
    if session is None:
        raise QuotationError(404, "This search has expired. Search again.", "search_expired")
    key = (viewer.user_id, body.search_id, *body.fare_ids)
    try:
        refs = live_flights._selected_refs(session, body.fare_ids)
        if any(ref.provider == TEST_PROVIDER for ref in refs):  # travelian#380: a made-up fare is never quoted to a customer
            raise QuotationError(422, "A test fare can't be quoted.", "test_fare")
        known = _PREVIEWED.get(key)
        if known and known[0] > time.monotonic():
            return session, _flights(refs), known[1], known[2]
        priced = await live_flights.reprice(body.search_id, body.fare_ids, viewer)
    except live_flights.RepriceError as error:
        raise QuotationError(error.status, error.message, error.code) from None
    return session, _flights(refs), priced.selling_total.amount_minor, priced.selling_total.currency


def _markup(fare_minor: int, markup_minor: int | None, percent: float | None) -> int:
    return round(fare_minor * percent / 100) if percent is not None else (markup_minor or 0)


async def create(viewer: BackOfficeUser, body: QuotationCreate) -> Quotation:
    if body.group_ticket_id:
        return await _create_group(viewer, body)
    session, flights, fare_minor, currency = await _fare(viewer, body)
    markup_minor = _markup(fare_minor, body.markup_minor, body.markup_percent)
    if body.expected_total_minor is not None and body.expected_total_minor != fare_minor + markup_minor:
        _PREVIEWED.pop((viewer.user_id, body.search_id, *body.fare_ids), None)
        raise QuotationError(409, "The fare changed since the preview. Check the new price, then share it again.", "price_changed")
    valid_until = _valid_until(body.valid_until)
    request = session.request.model_dump(mode="json")
    if body.markup_percent is not None:
        request["markup_percent"] = body.markup_percent
    return await run_in_threadpool(
        store.insert, agency_id=agency_id_of(viewer), user_id=viewer.user_id, customer_name=(body.customer_name or "").strip() or None,
        search_request=request, itinerary=flights, currency=currency, fare_minor=fare_minor, markup_minor=markup_minor,
        valid_until=valid_until)


async def preview(viewer: BackOfficeUser, body: QuotationPreview) -> tuple[Quotation, float | None]:
    """The quotation as it would be saved, without saving it, and the percentage its markup is (if it is one)."""
    if body.group_ticket_id:
        raise QuotationError(422, "A preview is for flight search fares.", "not_quotable")
    session, flights, fare_minor, currency = await _fare(viewer, body)
    at = time.monotonic()
    for key in [key for key, value in _PREVIEWED.items() if value[0] <= at]:
        del _PREVIEWED[key]
    _PREVIEWED.setdefault((viewer.user_id, body.search_id, *body.fare_ids), (at + PREVIEW_SECONDS, fare_minor, currency))
    agency = agency_id_of(viewer)
    markup_minor, percent = body.markup_minor, body.markup_percent
    if markup_minor is None and percent is None:
        usual = await run_in_threadpool(store.latest_markup, agency)
        if usual:
            last_fare, last_markup, last_percent = usual
            if last_percent is not None and round(last_fare * last_percent / 100) == last_markup:  # not revised to an amount since
                percent = last_percent
            else:
                markup_minor = last_markup
    sender = await run_in_threadpool(store.sender, agency) if agency else {}
    quotation = Quotation(
        id="", share_token="", agency_id=agency, agency_name=sender.get("agency_name"), created_by_user_id=viewer.user_id,
        customer_name=(body.customer_name or "").strip() or None, search_request=session.request.model_dump(mode="json"),
        itinerary=flights, currency=currency, fare_minor=fare_minor, markup_minor=_markup(fare_minor, markup_minor, percent),
        valid_until=_valid_until(body.valid_until), stored_status="draft", sent_at=None, accepted_at=None, revision=1, created_at=now(),
        has_logo=bool(sender.get("has_logo")), contact_phone=sender.get("contact_phone"), contact_email=sender.get("contact_email"),
        website=sender.get("website"))
    return quotation, percent


def _match(view: FlightSearchView, flights: list[dict]) -> list[str] | None:
    """The fare ids, in the order reprice takes them, of the same flights and fares in a fresh search; None when gone."""
    def same(flight, stored) -> bool:
        return flight.flight_number == stored.get("flight_number") and flight.departure_local == stored.get("departure_local")

    if view.itineraries is not None:  # multi-city
        for itinerary in view.itineraries:
            if len(itinerary.flights) != len(flights) or not all(same(a, b) for a, b in zip(itinerary.flights, flights)):
                continue
            wanted = [flight.get("fare_name") for flight in flights]
            for fare in itinerary.fares:
                if [leg.name for leg in fare.legs] == wanted:
                    return list(fare.fare_ids)
        return None
    ids = []
    for stored in flights:
        journey = next((j for j in view.journeys if j.direction == stored.get("direction", "outbound")), None)
        flight = next((f for f in journey.flights if same(f, stored)), None) if journey else None
        fare = next((f for f in flight.fares if f.name == stored.get("fare_name")), None) if flight else None
        if fare is None:
            return None
        ids.append(fare.id)
    return ids


async def revalidate(quotation: Quotation, viewer: BackOfficeUser) -> Revalidation:
    """Search the same trip again, find the same flights and fare, and reprice them for the caller. Nothing is changed."""
    if is_group(quotation):
        raise QuotationError(422, "A group quotation can't be turned into a booking here yet.", "group_quote_booking_not_supported")
    request = FlightSearchRequest.model_validate(quotation.search_request)
    if request.departure_date < now().date():
        raise QuotationError(409, "The departure date has passed. Make a new quotation.", "trip_in_the_past")
    from app.services import suppliers

    if suppliers.is_agency(viewer) and not any(suppliers.visible_to(s.code, viewer) for s in suppliers.SUPPLIERS if s.product == "flights"):
        raise QuotationError(409, "These flights or this fare aren't offered any more. Make a new quotation.", "fare_gone")  # issue 378
    view = await live_flights.search(request, viewer)
    if view.status != "complete":
        raise QuotationError(502, "The flight supplier couldn't be reached. Try again in a moment.", "supplier_unavailable")
    fare_ids = _match(view, quotation.itinerary)
    if fare_ids is None:
        raise QuotationError(409, "These flights or this fare aren't offered any more. Make a new quotation.", "fare_gone")
    try:
        priced = await live_flights.reprice(view.search_id, fare_ids, viewer)
    except live_flights.RepriceError as error:
        raise QuotationError(error.status, error.message, error.code) from None
    current = priced.selling_total.amount_minor
    return Revalidation(
        search_id=view.search_id, fare_ids=fare_ids, expires_at=view.expires_at,
        quoted_fare=FlightMoney(amount_minor=quotation.fare_minor, currency=quotation.currency),
        current_fare=FlightMoney(amount_minor=current, currency=priced.selling_total.currency),
        price_changed=current != quotation.fare_minor or priced.selling_total.currency != quotation.currency,
        current_total=FlightMoney(amount_minor=current + quotation.markup_minor, currency=priced.selling_total.currency))


def _need_open(quotation: Quotation) -> None:
    if quotation.status() == "accepted":
        raise QuotationError(409, "This quotation was already accepted.", "already_accepted")
    if quotation.status() == "expired":
        raise QuotationError(409, "This quotation has expired. Revise it to set a new valid-until time.", "expired")


async def accept(quotation: Quotation, viewer: BackOfficeUser, accept_price_change: bool) -> QuotationAccepted:
    """The customer said yes: revalidate. Nothing is saved here: a failed hold must not leave an Accepted quotation. The caller
    holds with the returned search_id and fare_ids, then records the booking (link_booking)."""
    _need_open(quotation)
    if is_group(quotation):
        raise QuotationError(422, "A group quotation can't be turned into a booking here yet. Book the group fare from Group Ticketing.",
                             "group_quote_booking_not_supported")
    result = await revalidate(quotation, viewer)
    if result.price_changed and not accept_price_change:
        raise QuotationError(409, f"The fare changed from {itinerary_pdf.money(result.quoted_fare.amount_minor, result.quoted_fare.currency)} to "
                                  f"{itinerary_pdf.money(result.current_fare.amount_minor, result.current_fare.currency)} since this quotation was made.",
                             "price_changed", quoted_fare=result.quoted_fare.model_dump(), current_fare=result.current_fare.model_dump(),
                             current_total=result.current_total.model_dump())
    return QuotationAccepted(quotation=view(quotation, viewer), revalidation=result)


def _flight_key(flight: dict) -> tuple[str, str, str, str]:
    return (re.sub(r"[\s-]", "", str(flight.get("flight_number") or "")).upper(), str(flight.get("departure_local") or ""),
            str(flight.get("origin") or ""), str(flight.get("destination") or ""))


def _booking_in_scope(booking: dict, viewer: BackOfficeUser) -> bool:
    agency = agency_id_of(viewer)
    if agency is None:  # back office: Travelian's own bookings
        return booking["agency_id"] is None
    return booking_store.agency_owns(booking["reference"], agency)


def _booking_mismatch(quotation: Quotation, booking: dict) -> str | None:
    """Why this booking is not the one made from this quotation (None when it is, as far as the data shows)."""
    if booking["product"] != "flight":
        return "This booking is not a flight booking."
    if booking["currency"] and booking["currency"] != quotation.currency:
        return "This booking is in a different currency than the quotation."
    if booking["created_at"] < quotation.created_at:
        return "This booking was made before the quotation."
    flights = booking["itinerary"] if isinstance(booking["itinerary"], list) else []
    if not flights:
        return "This booking's flights can't be checked against the quotation."
    if sorted(_flight_key(flight) for flight in flights) != sorted(_flight_key(flight) for flight in quotation.itinerary):
        return "This booking's flights are not the flights of the quotation."
    return None


async def link_booking(quotation: Quotation, viewer: BackOfficeUser, reference: str) -> Quotation:
    """Record the booking made from this quotation: it becomes Accepted and keeps the booking. Refused when the booking is not
    the caller's (same scope as the quotation), is not these flights, or already belongs to a quotation."""
    if quotation.booking_id:
        raise QuotationError(409, f"This quotation already became booking {quotation.booking_reference}.", "already_converted",
                             booking_id=quotation.booking_reference)
    if is_test_reference(reference):  # travelian#380
        raise QuotationError(422, "A test booking can't be linked to a quotation.", "test_booking")
    booking = await run_in_threadpool(store.find_booking, reference.strip())
    if booking is None or not await run_in_threadpool(_booking_in_scope, booking, viewer):  # another scope's: the same answer as none
        raise QuotationError(404, "No such booking.", "booking_not_found")
    problem = _booking_mismatch(quotation, booking)
    if problem:
        raise QuotationError(422, problem, "booking_not_matching")
    try:
        saved = await run_in_threadpool(store.link_booking, quotation.id, booking["id"])
    except IntegrityError:
        raise QuotationError(409, "This booking already belongs to another quotation.", "booking_already_linked") from None
    if saved is None or saved.booking_id != booking["id"]:  # another request linked this quotation first
        raise QuotationError(409, "This quotation already became a booking.", "already_converted")
    return saved


async def revise(quotation: Quotation, viewer: BackOfficeUser, body: QuotationRevise) -> Quotation:
    if quotation.status() == "accepted":
        raise QuotationError(409, "This quotation was already accepted.", "already_accepted")
    fields = {}
    if "customer_name" in body.model_fields_set:
        fields["customer_name"] = (body.customer_name or "").strip() or None
    if body.markup_minor is not None:
        fields["markup_minor"] = body.markup_minor
    if body.valid_until is not None:
        fields["valid_until"] = _valid_until(body.valid_until)
    elif quotation.status() == "expired":
        raise QuotationError(422, "This quotation has expired: choose a new valid-until time.", "invalid_valid_until")
    fare_minor = None
    if body.refresh_price and is_group(quotation):
        request = quotation.search_request
        party = Party(adults=request["adults"], children=request["children"], infants=request["infants"])
        fare_minor = (await _group_ticket(request["group"]["ticket_id"], viewer, party)).party_total.amount_minor
    elif body.refresh_price:
        fare_minor = (await revalidate(quotation, viewer)).current_fare.amount_minor
    if body.package is not None:
        package = body.package.model_dump(mode="json")
        fields["package"] = package if any(package.values()) else None
    # A new price, fewer lines or a bigger discount must not leave a total below zero or below what was already received.
    totals = store.package_totals((quotation.fare_minor if fare_minor is None else fare_minor) + fields.get("markup_minor", quotation.markup_minor),
                                  fields.get("package", quotation.package))
    if totals["total"] < 0:
        raise QuotationError(422, "The discount is more than the quotation. Lower the discount.", "discount_too_large")
    if totals["balance"] < 0:
        raise QuotationError(422, "The amount received is more than the total. Check the amount received.", "received_too_large")
    return await run_in_threadpool(store.revise, quotation.id, fields=fields, fare_minor=fare_minor)


async def send(quotation: Quotation) -> Quotation:
    _need_open(quotation)
    return await run_in_threadpool(store.mark_sent, quotation.id)


# ---------- views ----------

def _trip(quotation: Quotation) -> tuple[Trip, Travelers]:
    request = quotation.search_request
    return (Trip(origin=request["origin"], destination=request["destination"], departure_date=request["departure_date"],
                 return_date=request.get("return_date"), multi_city=bool(request.get("legs")), cabin=request.get("cabin", "economy")),
            Travelers(adults=request.get("adults", 1), children=request.get("children", 0), infants=request.get("infants", 0)))


def quoted_by(quotation: Quotation) -> str:
    return quotation.agency_name or "Travelian"


def package_view(quotation: Quotation) -> QuotationPackage | None:
    if not quotation.package:
        return None
    money = lambda minor: FlightMoney(amount_minor=minor, currency=quotation.currency)  # noqa: E731
    totals = store.package_totals(quotation.flights_minor, quotation.package)
    lines = {kind: [{**line, "amount": money(store.line_amount(kind, line)), **({"nights": store.nights(line)} if kind == "hotels" else {})}
                    for line in quotation.package.get(kind, [])] for kind in ("hotels", "visas", "services")}
    return QuotationPackage(**lines, flights=money(quotation.flights_minor), subtotal=money(totals["subtotal"]),
                            discount=money(totals["discount"]), received=money(totals["received"]), balance=money(totals["balance"]))


def view(quotation: Quotation, viewer: BackOfficeUser) -> QuotationView:
    trip, travelers = _trip(quotation)
    money = lambda minor: FlightMoney(amount_minor=minor, currency=quotation.currency)  # noqa: E731
    at = now()
    return QuotationView(
        id=quotation.id, product="group" if is_group(quotation) else "flight", status=quotation.status(at), expiring=quotation.expiring(at), customer_name=quotation.customer_name,
        quoted_by=quoted_by(quotation), trip=trip, travelers=travelers, flights=[QuoteFlight(**flight) for flight in quotation.itinerary],
        fare=money(quotation.fare_minor), markup=money(quotation.markup_minor), total=money(quotation.total_minor), package=package_view(quotation),
        valid_until=quotation.valid_until, sent_at=quotation.sent_at, accepted_at=quotation.accepted_at, revision=quotation.revision,
        created_at=quotation.created_at, share_token=quotation.share_token, can_change=can_change(quotation, viewer),
        booking_id=quotation.booking_reference)


def public_view(quotation: Quotation) -> PublicQuotationView:
    trip, travelers = _trip(quotation)
    at = now()
    return PublicQuotationView(
        product="group" if is_group(quotation) else "flight", logo_url=logo_url(quotation) if quotation.has_logo else None,
        quoted_by=quoted_by(quotation), customer_name=quotation.customer_name, trip=trip, travelers=travelers,
        agency_contact=QuotationAgencyContact(phone=quotation.contact_phone or None, email=quotation.contact_email or None,
                                              website=quotation.website or None) if quotation.agency_id else None,
        flights=[QuoteFlight(**flight) for flight in quotation.itinerary],
        total=FlightMoney(amount_minor=quotation.total_minor, currency=quotation.currency), package=package_view(quotation),
        valid_until=quotation.valid_until,
        expired=quotation.status(at) == "expired", accepted=quotation.status(at) == "accepted")


# ---------- sharing ----------

def page_url(quotation: Quotation) -> str:
    """The site's public page for this quotation (PUBLIC_SITE_URL, never hard-coded)."""
    return f"{settings.public_site_url.rstrip('/')}/quotation/{quotation.share_token}"


def logo_url(quotation: Quotation) -> str:
    """The sending agency's logo, served by the token of this quotation (never a value the client sends)."""
    return f"{settings.public_api_url}/v1/public/quotations/{quotation.share_token}/logo"


def pdf_url(quotation: Quotation) -> str:
    return f"{settings.public_api_url}/v1/public/quotations/{quotation.share_token}/pdf"


def _travelers_text(travelers: Travelers) -> str:
    parts = [(travelers.adults, "Adult"), (travelers.children, "Child"), (travelers.infants, "Infant")]
    return ", ".join(f"{count} {label if count == 1 else label + ('ren' if label == 'Child' else 's')}" for count, label in parts if count)


# What the customer is told (issue 423): the image and the WhatsApp text print these same lines, so they never disagree.
# Nothing about validity is among them.

#: The airline and flight number are shown only when they fit on one line of the image: (points of room, font size).
AIRLINE_LINE = (308, 12)


def _day(value: str | None) -> tuple[date | None, str]:
    """(date, "HH:MM") of a local time; the clock is empty when only the day is known."""
    try:
        moment = datetime.fromisoformat(value or "")
    except ValueError:
        return None, ""
    return moment.date(), (f"{moment:%H:%M}" if "T" in value else "")


def _span(minutes) -> str:
    return f"{minutes // 60}h {minutes % 60:02d}m" if isinstance(minutes, int) and minutes > 0 else ""


def _place(code: str) -> str:
    return itinerary_pdf.city(code) or code


def _airline_line(flight: dict) -> str:
    """"Salam Air OV 522", or "" when it would not fit on one line."""
    from reportlab.pdfbase.pdfmetrics import stringWidth

    _, name, number = itinerary_pdf.airline_of(flight)
    line = " ".join(part for part in (name, number) if part)
    room, size = AIRLINE_LINE
    return line if stringWidth(line, itinerary_pdf._fonts()[1], size) <= room else ""


def _stops_line(flight: dict, group: bool) -> str:
    """"1 stop via Sharjah, 8h 40m" (the wait at the stop); "" for a direct flight."""
    cities = flight.get("stop_cities") or []
    stops = flight.get("stops")
    if stops is None:
        if group and not cities:
            return ""  # a group fare doesn't say: nothing is claimed
        stops = len(cities)
    if not stops:
        return ""
    head = f"{stops} stop{'' if stops == 1 else 's'}"
    if not cities:
        return head
    waits = flight.get("layovers") or []
    waits = [_span(wait) for wait in waits] if len(waits) == len(cities) else [""] * len(cities)
    if len(cities) == 1:
        return f"{head} via {_place(cities[0])}" + (f", {waits[0]}" if waits[0] else "")
    return f"{head} via " + ", ".join(_place(city) + (f" ({wait})" if wait else "") for city, wait in zip(cities, waits))


def _bags(text: str) -> str:
    """The short baggage form, with "hand baggage" and "checked" said only where the form itself says which ("7+20 kg" is hand +
    checked); anything else (a lone "7 kg", "2 pc") is left as is, never guessed."""
    found = re.fullmatch(r"(\d+)\+(\d+(?:\+\d+)*) kg", text.strip())
    return f"{found[1]} kg hand baggage + {found[2]} kg checked" if found else text


def flight_lines(flight: dict, group: bool) -> list[tuple[str, str]]:
    """(kind, text) for one flight: route, airline, date, times, stops, baggage. A line with nothing to say is left out."""
    origin, destination = (flight.get("origin") or "").upper(), (flight.get("destination") or "").upper()
    leaves, departs = _day(flight.get("departure_local"))
    lands, arrives = _day(flight.get("arrival_local"))
    days = (lands - leaves).days if leaves and lands else 0
    if arrives and days:
        arrives += f" ({days:+d})"  # arrives days later: there is no arrival date line
    bags = _bags(flight.get("baggage") or baggage.UNKNOWN)
    lines = [("route", f"{_place(origin)} to {_place(destination)}"),
             ("airline", _airline_line(flight)),
             ("date", f"{leaves:%a}, {leaves.day} {leaves:%b %Y}" if leaves else ""),
             ("times", " · ".join(part for part in (f"Departs {departs}" if departs else "", f"Arrives {arrives}" if arrives else "") if part)),
             ("stops", _stops_line(flight, group)),
             ("baggage", bags if bags.startswith("Baggage") else f"Baggage: {bags}")]
    return [(kind, text) for kind, text in lines if text]


def party_line(quotation: Quotation) -> str:
    """Who and which cabin the price is for; "" for the usual one adult in economy."""
    trip, travelers = _trip(quotation)
    if (travelers.adults, travelers.children, travelers.infants) == (1, 0, 0) and trip.cabin == "economy":
        return ""
    return f"{_travelers_text(travelers)} · {trip.cabin.replace('_', ' ').capitalize()}"


def price_line(quotation: Quotation) -> str:
    label = "Total" if _adds_up(quotation) else "Price"
    return f"{label}: {itinerary_pdf.money(quotation.total_minor, quotation.currency)}"


def _money(quotation: Quotation, minor: int) -> str:
    return itinerary_pdf.money(minor, quotation.currency)


def _adds_up(quotation: Quotation) -> bool:
    """Whether the total is more than the flights' price alone: it has lines or a discount."""
    package = quotation.package or {}
    return any(package.get(key) for key in ("hotels", "visas", "services", "discount_minor"))


def _count(number: int, one: str) -> str:
    return f"{number} {one}{'' if number == 1 else 's'}"


def package_blocks(quotation: Quotation) -> list[list[str]]:
    """One block of lines per hotel, visa and service line: the same words in the WhatsApp text, the image and the PDF."""
    package = quotation.package or {}
    money = functools.partial(_money, quotation)
    day = lambda value: f"{date.fromisoformat(value):%a}, {date.fromisoformat(value).day} {date.fromisoformat(value):%b %Y}"  # noqa: E731
    blocks = []
    for line in package.get("hotels", []):
        blocks.append([f"Hotel: {line['hotel']}, {line['city']}",
                       f"Check-in {day(line['check_in'])}", f"Check-out {day(line['check_out'])}",
                       f"{_count(store.nights(line), 'night')} · {line['room_type']} · {line['meal_plan']}",
                       f"{_count(line['rooms'], 'room')}, {money(line['rate_minor'])} per night: {money(store.line_amount('hotels', line))}"])
    for line in package.get("visas", []):
        blocks.append([f"Visa: {line['country']}, {line['visa_type']}", f"Processing time: {line['processing_time']}",
                       f"{_count(line['passengers'], 'passenger')}, {money(line['fee_minor'])} each: {money(store.line_amount('visas', line))}"])
    for line in package.get("services", []):
        blocks.append([line["service"], f"Quantity {line['quantity']}, {money(line['rate_minor'])} each: {money(store.line_amount('services', line))}"])
    return blocks


def total_lines(quotation: Quotation) -> tuple[list[str], str, list[str]]:
    """(lines above the total, the total, lines below it): flights and discount; amount received and balance due."""
    package = quotation.package or {}
    above, below = [], []
    if _adds_up(quotation):
        above.append(f"Flights: {_money(quotation, quotation.flights_minor)}")
        if package.get("discount_minor"):
            above.append(f"Discount: -{_money(quotation, package['discount_minor'])}")
    if package.get("received_minor"):
        totals = store.package_totals(quotation.flights_minor, package)
        below = [f"Amount received: {_money(quotation, totals['received'])}", f"Balance due: {_money(quotation, totals['balance'])}"]
    return above, price_line(quotation), below


def image_text(quotation: Quotation) -> str:
    """The WhatsApp message sent with the image: the image's details, no link, ending with the sender's name."""
    group = is_group(quotation)
    lines = [f"Fare quotation from {quoted_by(quotation)}"]
    if quotation.customer_name:
        lines.append(f"For {quotation.customer_name}")
    for flight in quotation.itinerary:
        lines += ["", *(text for _, text in flight_lines(flight, group))]
    for block in package_blocks(quotation):
        lines += ["", *block]
    above, total, below = total_lines(quotation)
    lines += ["", *filter(None, (party_line(quotation), *above, total, *below))]
    if group:
        lines += ["", group_terms.TERM]
    lines += ["", quoted_by(quotation)]  # a forwarded message still says who it came from; no link (issue 423)
    return "\n".join(lines)


def whatsapp_text(quotation: Quotation) -> str:
    """The message without an image: the same text, no link (the page and PDF links stay as their own fields)."""
    return image_text(quotation)


def _wa(text: str) -> str:
    return "https://wa.me/?text=" + urllib.parse.quote(text, safe="")


def share(quotation: Quotation) -> QuotationShare:
    text, short = whatsapp_text(quotation), image_text(quotation)
    return QuotationShare(whatsapp_text=text, whatsapp_url=_wa(text), page_url=page_url(quotation), pdf_url=pdf_url(quotation),
                          image_text=short, image_whatsapp_url=_wa(short))
