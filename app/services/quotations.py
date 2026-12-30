"""Ticket quotations (gateway#101).

A quotation is made from a flight search result: the fares are repriced with the supplier now (the existing reprice, which
also prices them for the caller's own channel: an agency's price, or Travelian's), and what the customer needs is kept:
the flights as shown, the fare, the sender's markup and a valid-until time. Supplier names, supplier cost, margin and
internal ids are never stored or sent. Accepting one repeats the search and the reprice, so a fare that changed is shown
(and must be accepted) before anything is held: the hold itself is the existing flow, run with the returned search_id and
fare_ids. The quotation becomes Accepted only when the booking made from it is recorded (link_booking).

A manual quotation (source "manual") is an Umrah package or a flight typed in by hand. The gateway works out the selling price
per person and the total from the costs and markup typed; only those prices reach the customer. Accepting one marks it Accepted
and does nothing else: no supplier is called and nothing is held, booked or charged.
"""

from __future__ import annotations

import functools
import logging
import re
import time
import urllib.parse
from datetime import date, datetime, timedelta, timezone

from pydantic import ValidationError
from sqlalchemy.exc import IntegrityError
from starlette.concurrency import run_in_threadpool

from app.core.test_provider import TEST_PROVIDER, is_test_reference
from app.core.agency_user import agency_id_of
from app.core.config import settings
from app.core.field_visibility import BackOfficeUser
from app.db import bookings as booking_store
from app.db import quotations as store
from app.db.quotations import Quotation, extra_amount, hotel_nights
from app.schemas.flights import FlightSearchRequest
from app.schemas.live_flights import FlightMoney, FlightSearchView
from app.schemas.quotations import (ROOM_KINDS, ManualHotel, ManualPriceLine, ServiceExtraLine, UmrahPackageView, HotelExtraLine, VisaExtraLine, ManualQuotationCreate, PublicQuotationView, QuotationAgencyContact, QuoteFlight, QuotationAccepted, QuotationCreate, QuotationPreview, QuotationRevise, QuotationShare,
                                    QuotationView, Revalidation, Travelers, Trip)
from app.services import baggage, group_terms, itinerary_pdf, live_flights
from app.services.group_ticketing_view import Party

logger = logging.getLogger(__name__)

MAX_VALIDITY = timedelta(days=30)
DEFAULT_VALIDITY = timedelta(hours=24)
#: What of a flight is kept: what the customer is shown. No provider, supplier name, cost or internal reference.
_FLIGHT_KEYS = ("direction", "leg", "origin", "destination", "airline_code", "airline_name", "flight_number", "departure_local",
                "arrival_local", "duration_minutes", "stops", "stop_cities", "layovers", "fare_name", "baggage", "meal", "refundable", "status", "segments")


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
                  "arrival_local": at(leg.arrival_date, leg.arrival_time), "baggage": leg.baggage_label, "meal": leg.meal,
                  "refundable": False}  # a group fare is non-refundable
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
    # Each traveler type's selling price, so the print has one fare row for each (travelian#576).
    prices = (("ADT", body.adults, view.selling_price), ("CHD", body.children, view.child_selling_price),
              ("INF", body.infants, view.infant_selling_price))
    request["passenger_prices"] = [{"type": kind, "count": count, "each_minor": money.amount_minor} for kind, count, money in prices if count and money]
    if not request["departure_date"]:
        raise QuotationError(422, "This group fare can't be quoted: its departure date is missing.", "not_quotable")
    return await run_in_threadpool(
        store.insert, agency_id=agency_id_of(viewer), user_id=viewer.user_id, customer_name=(body.customer_name or "").strip() or None,
        search_request=request, itinerary=flights, currency=view.party_total.currency, fare_minor=view.party_total.amount_minor,
        markup_minor=body.markup_minor, valid_until=_valid_until(body.valid_until), source="group")


#: The fare priced for a preview is kept this long, so the quotation saved from it costs what was previewed and a change of
#: markup doesn't ask the supplier again. (user id, search id, fare ids) -> (until, fare minor units, currency).
PREVIEW_SECONDS = 180
_PREVIEWED: dict[tuple, tuple[float, int, str, list]] = {}


async def _fare(viewer: BackOfficeUser, body: QuotationCreate) -> tuple[object, list[dict], int, str]:
    """(search session, flights, fare in minor units, currency, fare per passenger type) of the chosen fares, priced for the caller."""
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
            return session, _flights(refs), known[1], known[2], known[3]
        priced = await live_flights.reprice(body.search_id, body.fare_ids, viewer)
    except live_flights.RepriceError as error:
        raise QuotationError(error.status, error.message, error.code) from None
    # Each passenger type's fare, so the quotation can print one row for each (travelian#558).
    each = [{"type": p.type, "count": p.count, "each_minor": p.selling_each.amount_minor} for p in priced.passengers]
    return session, _flights(refs), priced.selling_total.amount_minor, priced.selling_total.currency, each


def _markup(fare_minor: int, markup_minor: int | None, percent: float | None) -> int:
    return round(fare_minor * percent / 100) if percent is not None else (markup_minor or 0)


async def create(viewer: BackOfficeUser, body: QuotationCreate) -> Quotation:
    if body.group_ticket_id:
        return await _create_group(viewer, body)
    session, flights, fare_minor, currency, each = await _fare(viewer, body)
    markup_minor = _markup(fare_minor, body.markup_minor, body.markup_percent)
    if body.expected_total_minor is not None and body.expected_total_minor != fare_minor + markup_minor:
        _PREVIEWED.pop((viewer.user_id, body.search_id, *body.fare_ids), None)
        raise QuotationError(409, "The fare changed since the preview. Check the new price, then share it again.", "price_changed")
    valid_until = _valid_until(body.valid_until)
    request = session.request.model_dump(mode="json")
    if body.markup_percent is not None:
        request["markup_percent"] = body.markup_percent
    request["passenger_prices"] = each
    phone = (body.customer_phone or "").strip() or None
    return await run_in_threadpool(
        store.insert, agency_id=agency_id_of(viewer), user_id=viewer.user_id, customer_name=(body.customer_name or "").strip() or None,
        search_request=request, itinerary=flights, currency=currency, fare_minor=fare_minor, markup_minor=markup_minor,
        valid_until=valid_until, customer_phone=phone, show_contact=bool(phone))


async def preview(viewer: BackOfficeUser, body: QuotationPreview) -> tuple[Quotation, float | None]:
    """The quotation as it would be saved, without saving it, and the percentage its markup is (if it is one)."""
    if body.group_ticket_id:
        raise QuotationError(422, "A preview is for flight search fares.", "not_quotable")
    session, flights, fare_minor, currency, each = await _fare(viewer, body)
    at = time.monotonic()
    for key in [key for key, value in _PREVIEWED.items() if value[0] <= at]:
        del _PREVIEWED[key]
    _PREVIEWED.setdefault((viewer.user_id, body.search_id, *body.fare_ids), (at + PREVIEW_SECONDS, fare_minor, currency, each))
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
        customer_name=(body.customer_name or "").strip() or None,
        search_request={**session.request.model_dump(mode="json"), "passenger_prices": each},
        customer_phone=(body.customer_phone or "").strip() or None, show_contact=bool((body.customer_phone or "").strip()),
        itinerary=flights, currency=currency, fare_minor=fare_minor, markup_minor=_markup(fare_minor, markup_minor, percent),
        valid_until=_valid_until(body.valid_until), stored_status="draft", sent_at=None, accepted_at=None, revision=1, created_at=now(),
        has_logo=bool(sender.get("has_logo")), contact_phone=sender.get("contact_phone"), contact_email=sender.get("contact_email"),
        website=sender.get("website"), tagline=sender.get("tagline"), office_address=sender.get("office_address"), prepared_by=await run_in_threadpool(store.user_name, viewer.user_id))
    return quotation, percent


# ---------- manual quotations ----------

PRICE_LABEL = {"adult": "Adult", "child": "Child", "infant": "Infant", "sharing": "Sharing", "quad": "Quad", "triple": "Triple", "double": "Double"}


def is_manual(quotation: Quotation) -> bool:
    return quotation.search_request.get("source") == "manual"  # as is_group reads the product


def product_of(quotation: Quotation) -> str:
    return quotation.product or ("group" if is_group(quotation) else "flight")


def _price_lines(body: ManualQuotationCreate, markup_minor: int | None, percent: float | None) -> tuple[list[dict], int, int]:
    """(price lines, cost of every traveler, markup on them). A percentage goes on each cost; an amount is spread equally over
    adults and children (an infant's price carries none), rounded up to the paisa so each person's price is whole."""
    typed = [line for line in body.prices if line.count or body.product == "umrah"]
    heads = sum(line.count for line in typed if line.kind != "infant")
    each = -(-(markup_minor or 0) // heads)
    lines = []
    for line in typed:
        extra = round(line.cost_minor * percent / 100) if percent is not None else (each if line.kind != "infant" else 0)
        lines.append({"kind": line.kind, "label": PRICE_LABEL[line.kind], "count": line.count, "cost_minor": line.cost_minor,
                      "price_minor": line.cost_minor + extra})
    cost = sum(line["count"] * line["cost_minor"] for line in lines)
    return lines, cost, sum(line["count"] * line["price_minor"] for line in lines) - cost


def _manual_flight(flight, leg: int | None) -> dict:
    lands = flight.date + timedelta(days=1 if flight.arrival_time < flight.departure_time else 0)
    kept = {"direction": flight.direction, "leg": leg, "origin": flight.origin, "destination": flight.destination,
            "airline_name": flight.airline, "flight_number": flight.flight_number,
            "departure_local": f"{flight.date.isoformat()}T{flight.departure_time}", "arrival_local": f"{lands.isoformat()}T{flight.arrival_time}",
            "stops": max(flight.stops, len(flight.via)), "stop_cities": list(flight.via), "baggage": flight.baggage, "meal": flight.meal,
            "fare_name": flight.fare_name, "status": flight.status}
    return {key: value for key, value in kept.items() if value is not None}


def added(quotation: Quotation, tick: str) -> bool:
    """A manual quotation prints an optional part only when the sender ticked it."""
    return bool(quotation.search_request.get(tick))


def _manual_fields(body: ManualQuotationCreate, markup_minor: int | None, percent: float | None) -> dict:
    """What is stored of a manual quotation."""
    lines, cost, markup = _price_lines(body, markup_minor, percent)
    request = {"source": "manual", **({"markup_percent": percent} if percent is not None else {"markup_minor": markup_minor or 0})}
    request.update({tick: True for tick in ("show_per_person", "show_validity") if getattr(body, tick)})
    if body.pnr:
        request["pnr"] = body.pnr
    if body.passengers:
        request["passengers"] = [passenger.model_dump() for passenger in body.passengers]
    multi = body.trip_type == "multicity"
    return {"customer_name": (body.customer_name or "").strip() or None, "search_request": request,
            "itinerary": [_manual_flight(flight, index + 1 if multi else None) for index, flight in enumerate(body.flights)],
            "price_lines": lines, "package": body.umrah.model_dump(mode="json") if body.umrah else None,
            "refund_note": (body.refund_note or "").strip() or None, "notes": (body.notes or "").strip() or None,
            "extra_lines": [line.model_dump(mode="json", exclude_none=True) for line in body.extra_lines] or None, "discount_minor": body.discount_minor, "tax_minor": body.tax_minor,
            "customer_phone": body.customer_phone, "customer_email": body.customer_email, "show_contact": body.show_contact,
            "fare_minor": cost, "markup_minor": markup}


def _check_amounts(cost: int, markup: int, extra_lines: list[dict] | None, discount: int, received: int = 0, tax: int = 0) -> int:
    """The total, refusing a discount bigger than the subtotal or a total below what was already received."""
    subtotal = cost + markup + sum(extra_amount(line) for line in extra_lines or [])
    if discount > subtotal:
        raise QuotationError(422, "The discount is more than the subtotal. Lower the discount.", "discount_too_large")
    if received > subtotal - discount + tax:
        raise QuotationError(422, "The amount received is more than the total. Change the amount received first.", "received_too_large")
    return subtotal - discount + tax


def _draft(viewer: BackOfficeUser, body: ManualQuotationCreate, fields: dict) -> Quotation:
    """The quotation as it would be saved, for the preview image."""
    agency = agency_id_of(viewer)
    sender = store.sender(agency) if agency else {}
    _check_amounts(fields["fare_minor"], fields["markup_minor"], fields["extra_lines"], fields["discount_minor"], tax=fields["tax_minor"])
    return Quotation(
        quote_terms=sender.get("quote_terms") if agency else store.quote_terms(None), prepared_by=store.user_name(viewer.user_id),
        id="", share_token="", agency_id=agency, agency_name=sender.get("agency_name"), created_by_user_id=viewer.user_id, currency="PKR",
        valid_until=_valid_until(body.valid_until), stored_status="draft", sent_at=None, accepted_at=None, revision=1, created_at=now(),
        has_logo=bool(sender.get("has_logo")), contact_phone=sender.get("contact_phone"), contact_email=sender.get("contact_email"),
        website=sender.get("website"), tagline=sender.get("tagline"), office_address=sender.get("office_address"), source="manual", product=body.product, **fields)


async def manual_preview(viewer: BackOfficeUser, body: ManualQuotationCreate) -> tuple[Quotation, float | None]:
    """The manual quotation as it would be saved, without saving it, and the percentage its markup is (if it is one). With no
    markup given it starts at the one last used for this product in the caller's scope."""
    markup_minor, percent = body.markup_minor, body.markup_percent
    if markup_minor is None and percent is None:
        usual = await run_in_threadpool(store.latest_manual_request, agency_id_of(viewer), body.product) or {}
        markup_minor, percent = usual.get("markup_minor"), usual.get("markup_percent")
    return await run_in_threadpool(_draft, viewer, body, _manual_fields(body, markup_minor, percent)), percent


async def create_manual(viewer: BackOfficeUser, body: ManualQuotationCreate) -> Quotation:
    fields = _manual_fields(body, body.markup_minor, body.markup_percent)
    total = _check_amounts(fields["fare_minor"], fields["markup_minor"], fields["extra_lines"], fields["discount_minor"])
    if body.expected_total_minor is not None and body.expected_total_minor != total:
        raise QuotationError(409, "The total changed since the preview. Check the new price, then save it again.", "price_changed")
    return await run_in_threadpool(
        store.insert, agency_id=agency_id_of(viewer), user_id=viewer.user_id, currency="PKR", valid_until=_valid_until(body.valid_until),
        source="manual", product=body.product, **fields)


def _typed(quotation: Quotation) -> ManualQuotationCreate:
    """What was typed, read back from what is stored, to edit it."""
    flights = [{"direction": f.get("direction", "outbound"), "origin": f["origin"], "destination": f["destination"], "airline": f["airline_name"],
                "flight_number": f["flight_number"], "date": f["departure_local"][:10], "departure_time": f["departure_local"][11:16],
                "arrival_time": f["arrival_local"][11:16], "stops": f.get("stops", 0), "via": f.get("stop_cities", []),
                "baggage": f.get("baggage"), "meal": f.get("meal"), "fare_name": f.get("fare_name"), "status": f.get("status")} for f in quotation.itinerary]
    trip_type = None
    if quotation.product == "flight":
        trip_type = ("multicity" if any(f.get("leg") for f in quotation.itinerary)
                     else "roundtrip" if any(f.get("direction") == "return" for f in quotation.itinerary) else "oneway")
    return ManualQuotationCreate(
        product=quotation.product, trip_type=trip_type, customer_name=quotation.customer_name, flights=flights, umrah=quotation.package,
        prices=[{key: line[key] for key in ("kind", "count", "cost_minor")} for line in quotation.price_lines],
        markup_minor=quotation.search_request.get("markup_minor"), markup_percent=quotation.search_request.get("markup_percent"),
        extra_lines=quotation.extra_lines or [], discount_minor=quotation.discount_minor, tax_minor=quotation.tax_minor,
        pnr=quotation.search_request.get("pnr"), passengers=quotation.search_request.get("passengers") or [], customer_phone=quotation.customer_phone,
        customer_email=quotation.customer_email, show_contact=quotation.show_contact,
        show_per_person=added(quotation, "show_per_person"), show_validity=added(quotation, "show_validity"),
        refund_note=quotation.refund_note, notes=quotation.notes, valid_until=quotation.valid_until)


def _manual_revision(quotation: Quotation, body: QuotationRevise) -> dict:
    """The stored fields a revision of a manual quotation changes (beyond the customer name and valid-until time)."""
    typed = body.manual
    if typed is None:
        if body.markup_minor is None:
            return {}
        typed, markup = _typed(quotation), body.markup_minor
        fields = _manual_fields(typed, markup, None)
        return {key: fields[key] for key in ("search_request", "price_lines", "fare_minor", "markup_minor")}
    if typed.product != quotation.product:
        raise QuotationError(422, "A quotation can't change from Umrah to flight. Make a new quotation.", "product_changed")
    return _manual_fields(typed, typed.markup_minor, typed.markup_percent)


async def record_received(quotation: Quotation, body) -> Quotation:
    """Note what the customer has paid. Nothing is charged, booked or posted to a ledger or wallet."""
    if not is_manual(quotation):
        raise QuotationError(422, "Only a manual quotation keeps an amount received.", "not_manual")
    if body.received_minor > quotation.total_minor:
        raise QuotationError(422, "The amount received is more than the total. Check the amount received.", "received_too_large")
    return await run_in_threadpool(store.set_received, quotation.id, body.received_minor, body.show_balance)


def _stored(build):
    """A stored row that no longer passes validation hides that part; it never breaks the view or the list."""
    try:
        return build()
    except (ValidationError, KeyError, TypeError, ValueError):
        logger.warning("A stored quotation part failed validation")
        return None


def _hotel(hotel: dict) -> ManualHotel:
    return ManualHotel(**hotel, nights=nights(hotel))


def nights(hotel: dict) -> int | None:
    """Worked out from check-in and check-out; None when no dates were added."""
    if not (hotel.get("check_in") and hotel.get("check_out")):
        return None
    return (date.fromisoformat(hotel["check_out"]) - date.fromisoformat(hotel["check_in"])).days


def package_view(quotation: Quotation) -> UmrahPackageView | None:
    package = quotation.package
    if not package:
        return None
    return _stored(lambda: UmrahPackageView(**{**package, "makkah": _hotel(package["makkah"]), "madinah": _hotel(package["madinah"])}))


def manual_parts(quotation: Quotation, public: bool = False) -> dict:
    """The manual quotation's parts of a view. Public: contact details and the balance only when ticked."""
    if not is_manual(quotation):
        return {}
    money = lambda minor: FlightMoney(amount_minor=minor, currency=quotation.currency)  # noqa: E731
    def extra(line: dict):
        if line["kind"] == "hotel":
            return HotelExtraLine(**line, nights=hotel_nights(line), amount=money(extra_amount(line)))
        return (VisaExtraLine if line["kind"] == "visa" else ServiceExtraLine)(**line, amount=money(extra_amount(line)))

    extras = _stored(lambda: [extra(line) for line in quotation.extra_lines or []])
    contact, balance = not public or quotation.show_contact, not public or quotation.show_balance
    return {"price_lines": _stored(lambda: price_lines_view(quotation)), "package": package_view(quotation), "extra_lines": extras or None,
            "subtotal": money(quotation.subtotal_minor), "discount": money(quotation.discount_minor), "tax": money(quotation.tax_minor),
            "customer_phone": quotation.customer_phone if contact else None, "customer_email": quotation.customer_email if contact else None,
            "received": money(quotation.received_minor) if balance else None,
            "balance": money(quotation.total_minor - quotation.received_minor) if balance else None,
            "refund_note": quotation.refund_note, "notes": quotation.notes,
            **({} if public else {"show_contact": quotation.show_contact, "show_balance": quotation.show_balance})}


def price_lines_view(quotation: Quotation) -> list[ManualPriceLine] | None:
    """The selling prices: never the cost."""
    if not quotation.price_lines:
        return None
    return [ManualPriceLine(kind=line["kind"], label=line["label"], count=line["count"],
                            price=FlightMoney(amount_minor=line["price_minor"], currency=quotation.currency)) for line in quotation.price_lines]


def _long_day(value: str) -> str:
    day = date.fromisoformat(value)
    return f"{day:%a}, {day.day} {day:%b %Y}"


def travel_dates(package: dict) -> str:
    """"" when no travel date was added."""
    leaves, back = package.get("departure_date"), package.get("return_date")
    if leaves and back:
        return f"{_long_day(leaves)} to {_long_day(back)}"
    return f"Departs {_long_day(leaves)}" if leaves else f"Returns {_long_day(back)}" if back else ""


def package_lines(quotation: Quotation) -> list[str]:
    """Package name, then the departure city and travel dates that were added."""
    package = quotation.package
    city = package.get("departure_city")
    return [line for line in (package["name"], f"Departure from {city}" if city else "", travel_dates(package)) if line]


def hotel_lines(quotation: Quotation) -> list[list[str]]:
    """One block per city: the hotel, then whatever was added: check-in and check-out, nights, distance, meals."""
    blocks = []
    for key, city, place in (("makkah", "Makkah", "the Haram"), ("madinah", "Madinah", "Masjid an-Nabawi")):
        hotel = quotation.package[key]
        block, stay, far = [f"{city}: {hotel['name']}"], nights(hotel), hotel.get("distance_m")
        if stay is not None:
            block += [f"Check-in {_long_day(hotel['check_in'])}", f"Check-out {_long_day(hotel['check_out'])}"]
        facts = [f"{stay} night{'' if stay == 1 else 's'}" if stay is not None else "", f"{far:,} m to {place}" if far is not None else ""]
        if any(facts):
            block.append(" · ".join(part for part in facts if part))
        if hotel.get("meals"):
            block.append(f"Meals: {hotel['meals']}")
        blocks.append(block)
    return blocks


def inclusion_lines(quotation: Quotation) -> list[str]:
    """The ticks, the transport note, and "Ticket not included" when no flight is listed and the ticket is not ticked."""
    package = quotation.package
    ticks = " · ".join(f"✓ {name.capitalize()}" for name in ("visa", "transport", "ziyarat", "ticket") if package["inclusions"].get(name))
    missing = "Ticket not included" if not quotation.itinerary and not package["inclusions"].get("ticket") else None
    return [line for line in (ticks, package.get("transport_note"), missing) if line]


def manual_price_text(quotation: Quotation) -> list[str]:
    return [f"{line['label']}: {itinerary_pdf.money(line['price_minor'], quotation.currency)}"
            + (f" × {line['count']}" if line["count"] else "") for line in quotation.price_lines]


def extra_blocks(quotation: Quotation) -> list[list[str]]:
    """One block per visa, hotel, transport or other line."""
    money = functools.partial(itinerary_pdf.money, currency=quotation.currency)
    blocks = []
    for line in quotation.extra_lines or []:
        if line["kind"] == "visa":
            count = line["passengers"]
            blocks.append([f"Visa: {line['country']}, {line['visa_type']}, {line['entries']}", f"Processing time: {line['processing_time']}",
                           f"{count} passenger{'' if count == 1 else 's'} × {money(line['fee_minor'])}: {money(extra_amount(line))}"])
        elif line["kind"] == "hotel":
            nights, rooms = hotel_nights(line), line["rooms"]
            blocks.append([f"Hotel: {', '.join(part for part in (line['hotel'], line.get('city')) if part)}",
                           f"{rooms} room{'' if rooms == 1 else 's'} × {nights} night{'' if nights == 1 else 's'} × {money(line['rate_minor'])}: "
                           f"{money(extra_amount(line))}"])
        else:
            blocks.append([line["name"], f"{line['quantity']} × {money(line['rate_minor'])}: {money(extra_amount(line))}"])
    return blocks


def total_lines(quotation: Quotation) -> tuple[list[str], str, list[str]]:
    """(lines above the total, the total, lines below it): subtotal, discount and tax; amount received and balance due."""
    money = functools.partial(itinerary_pdf.money, currency=quotation.currency)
    above = ([f"Subtotal: {money(quotation.subtotal_minor)}",
              *([f"Discount: -{money(quotation.discount_minor)}"] if quotation.discount_minor else []),
              *([f"Tax: {money(quotation.tax_minor)}"] if quotation.tax_minor else [])]
             if quotation.discount_minor or quotation.tax_minor else [])
    below = ([f"Amount received: {money(quotation.received_minor)}",
              f"Balance due: {money(quotation.total_minor - quotation.received_minor)}"] if quotation.show_balance else [])
    return above, f"Total: {money(quotation.total_minor)}", below


def contact_line(quotation: Quotation) -> str:
    """The customer's phone and email, only when the sender ticked it."""
    if not quotation.show_contact:
        return ""
    return " · ".join(part for part in (quotation.customer_phone, quotation.customer_email) if part)


def manual_footer(quotation: Quotation) -> list[str]:
    until = f"Valid until {itinerary_pdf.pkt(quotation.valid_until)}" if added(quotation, "show_validity") else ""
    return [line for line in (quotation.refund_note, quotation.notes, until) if line]


def customer_line(quotation: Quotation) -> str:
    """"" when no customer name was added."""
    if not quotation.customer_name:
        return ""
    day = quotation.created_at.astimezone(itinerary_pdf.PKT)
    return f"Quotation for {quotation.customer_name} · {day.day} {day:%b %Y}"


def _manual_text(quotation: Quotation) -> str:
    """The WhatsApp text of a manual quotation: the lines of its image."""
    lines = [f"{'Umrah' if quotation.product == 'umrah' else 'Fare'} quotation from {quoted_by(quotation)}", *filter(None, [customer_line(quotation), contact_line(quotation)])]
    if quotation.package:
        lines += ["", *package_lines(quotation)]
    for flight in quotation.itinerary:
        lines += ["", *(text for _, text in flight_lines(flight, False))]
    if quotation.package:
        for block in hotel_lines(quotation):
            lines += ["", *block]
        lines += ["", *inclusion_lines(quotation)]
    for block in extra_blocks(quotation):
        lines += ["", *block]
    above, total, below = total_lines(quotation)
    each = ["Price per person", *manual_price_text(quotation)] if added(quotation, "show_per_person") else []
    footer = manual_footer(quotation)
    lines += ["", *each, *above, total, *below, "", *footer, *([""] if footer else []),
              quoted_by(quotation)]
    return "\n".join(lines)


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
    if is_manual(quotation):
        raise QuotationError(422, "A manual quotation has no supplier fare to check.", "manual_quote")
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
    if is_manual(quotation):  # nothing is searched, held, booked or charged
        saved = await run_in_threadpool(store.accept, quotation.id)
        return QuotationAccepted(quotation=view(saved, viewer))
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
    if is_manual(quotation):
        raise QuotationError(422, "A manual quotation can't be linked to a booking.", "manual_quote")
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
    if is_manual(quotation):
        if body.refresh_price:
            raise QuotationError(422, "A manual quotation has no supplier fare to check.", "manual_quote")
        if body.manual is not None and body.manual.valid_until is not None and body.valid_until is None:
            if body.manual.valid_until != quotation.valid_until:  # sent back unchanged: keep it, even when it has passed
                fields["valid_until"] = _valid_until(body.manual.valid_until)
        if body.manual is not None and body.markup_minor is not None:
            raise QuotationError(422, "Send the markup inside manual, not beside it.", "two_markups")
        # The typed markup is an input to pricing, never stored as is: the stored markup is what the priced lines add up to.
        fields.pop("markup_minor", None)
        stored = {**_manual_revision(quotation, body), **fields}
        _check_amounts(stored.get("fare_minor", quotation.fare_minor), stored.get("markup_minor", quotation.markup_minor),
                       stored.get("extra_lines", quotation.extra_lines), stored.get("discount_minor", quotation.discount_minor),
                       quotation.received_minor, stored.get("tax_minor", quotation.tax_minor))
        fare_minor = stored.pop("fare_minor", None)
        return await run_in_threadpool(store.revise, quotation.id, fields=stored, fare_minor=fare_minor)
    if body.manual is not None:
        raise QuotationError(422, "Only a manual quotation can be edited this way.", "not_manual")
    fare_minor = None
    if body.refresh_price and is_group(quotation):
        request = quotation.search_request
        party = Party(adults=request["adults"], children=request["children"], infants=request["infants"])
        fare_minor = (await _group_ticket(request["group"]["ticket_id"], viewer, party)).party_total.amount_minor
    elif body.refresh_price:
        fare_minor = (await revalidate(quotation, viewer)).current_fare.amount_minor
    return await run_in_threadpool(store.revise, quotation.id, fields=fields, fare_minor=fare_minor)


async def send(quotation: Quotation) -> Quotation:
    _need_open(quotation)
    return await run_in_threadpool(store.mark_sent, quotation.id)


# ---------- views ----------

def trip_of(quotation: Quotation) -> tuple[Trip, Travelers]:
    if is_manual(quotation):
        return _manual_trip(quotation)
    request = quotation.search_request
    return (Trip(origin=request["origin"], destination=request["destination"], departure_date=request["departure_date"],
                 return_date=request.get("return_date"), multi_city=bool(request.get("legs")), cabin=request.get("cabin", "economy")),
            Travelers(adults=request.get("adults", 1), children=request.get("children", 0), infants=request.get("infants", 0)))


def _manual_trip(quotation: Quotation) -> tuple[Trip, Travelers]:
    """No cabin is typed (""). An Umrah quotation's trip is its departure city and travel dates."""
    counts = {line["kind"]: line["count"] for line in quotation.price_lines}
    travelers = Travelers(adults=counts.get("adult", 0) + sum(counts.get(kind, 0) for kind in ROOM_KINDS),
                          children=counts.get("child", 0), infants=counts.get("infant", 0))
    if quotation.package:
        package = quotation.package
        return (Trip(origin=package["departure_city"] or "", destination="Umrah", departure_date=package["departure_date"],
                     return_date=package["return_date"], cabin=""), travelers)
    flights = quotation.itinerary
    outbound = [flight for flight in flights if flight.get("direction") != "return"]
    back = next((flight for flight in flights if flight.get("direction") == "return"), None)
    return (Trip(origin=outbound[0]["origin"], destination=outbound[-1]["destination"], departure_date=outbound[0]["departure_local"][:10],
                 return_date=back["departure_local"][:10] if back else None, multi_city=any(f.get("leg") for f in flights), cabin=""), travelers)


def quoted_by(quotation: Quotation) -> str:
    return quotation.agency_name or "Travelian"


def view(quotation: Quotation, viewer: BackOfficeUser) -> QuotationView:
    trip, travelers = trip_of(quotation)
    money = lambda minor: FlightMoney(amount_minor=minor, currency=quotation.currency)  # noqa: E731
    at = now()
    return QuotationView(
        id=quotation.id, product=product_of(quotation), source="manual" if is_manual(quotation) else "group" if is_group(quotation) else "search",
        **manual_parts(quotation),
        manual=_stored(lambda: _typed(quotation)) if is_manual(quotation) and can_change(quotation, viewer) else None, status=quotation.status(at), expiring=quotation.expiring(at), customer_name=quotation.customer_name,
        quoted_by=quoted_by(quotation), trip=trip, travelers=travelers, flights=[QuoteFlight(**flight) for flight in quotation.itinerary],
        fare=money(quotation.fare_minor), markup=money(quotation.markup_minor), total=money(quotation.total_minor),
        valid_until=quotation.valid_until, sent_at=quotation.sent_at, accepted_at=quotation.accepted_at, revision=quotation.revision,
        created_at=quotation.created_at, share_token=quotation.share_token, can_change=can_change(quotation, viewer),
        booking_id=quotation.booking_reference)


def public_view(quotation: Quotation) -> PublicQuotationView:
    trip, travelers = trip_of(quotation)
    at = now()
    return PublicQuotationView(
        product=product_of(quotation), **manual_parts(quotation, public=True),
        logo_url=logo_url(quotation) if quotation.has_logo else None,
        quoted_by=quoted_by(quotation), customer_name=quotation.customer_name, trip=trip, travelers=travelers,
        agency_contact=QuotationAgencyContact(phone=quotation.contact_phone or None, email=quotation.contact_email or None,
                                              website=quotation.website or None) if quotation.agency_id else None,
        flights=[QuoteFlight(**flight) for flight in quotation.itinerary],
        total=FlightMoney(amount_minor=quotation.total_minor, currency=quotation.currency), valid_until=quotation.valid_until,
        show_per_person=added(quotation, "show_per_person") if is_manual(quotation) else None,
        show_validity=added(quotation, "show_validity") if is_manual(quotation) else None,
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


def stops_line(flight: dict, group: bool) -> str:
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


def flight_lines(flight: dict, group: bool) -> list[tuple[str, str]]:
    """(kind, text) for one flight: route, airline, date, times, stops, baggage. A line with nothing to say is left out."""
    origin, destination = (flight.get("origin") or "").upper(), (flight.get("destination") or "").upper()
    leaves, departs = _day(flight.get("departure_local"))
    lands, arrives = _day(flight.get("arrival_local"))
    days = (lands - leaves).days if leaves and lands else 0
    if arrives and days:
        arrives += f" ({days:+d})"  # arrives days later: there is no arrival date line
    lines = [("route", f"{_place(origin)} to {_place(destination)}"),
             ("airline", _airline_line(flight)),
             ("date", f"{leaves:%a}, {leaves.day} {leaves:%b %Y}" if leaves else ""),
             ("times", " · ".join(part for part in (f"Departs {departs}" if departs else "", f"Arrives {arrives}" if arrives else "") if part)),
             ("stops", stops_line(flight, group)),
             ("baggage", baggage.bags_text(flight.get("baggage")))]
    return [(kind, text) for kind, text in lines if text]


def party_line(quotation: Quotation) -> str:
    """Who and which cabin the price is for; "" for the usual one adult in economy."""
    trip, travelers = trip_of(quotation)
    if (travelers.adults, travelers.children, travelers.infants) == (1, 0, 0) and trip.cabin == "economy":
        return ""
    return f"{_travelers_text(travelers)} · {trip.cabin.replace('_', ' ').capitalize()}"


def price_line(quotation: Quotation) -> str:
    return f"Price: {itinerary_pdf.money(quotation.total_minor, quotation.currency)}"


def image_text(quotation: Quotation) -> str:
    """The WhatsApp message sent with the image: the image's details, no link, ending with the sender's name."""
    if is_manual(quotation):
        return _manual_text(quotation)
    group = is_group(quotation)
    lines = [f"Fare quotation from {quoted_by(quotation)}"]
    if quotation.customer_name:
        lines.append(f"For {quotation.customer_name}")
    for flight in quotation.itinerary:
        lines += ["", *(text for _, text in flight_lines(flight, group))]
    lines += ["", *filter(None, (party_line(quotation), price_line(quotation)))]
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
