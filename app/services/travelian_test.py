"""The "Travelian Test" flight provider (travelian#380): test the whole booking flow without a real supplier.

Nothing here calls a supplier. A test booking is an ordinary row of `bookings` with provider_id "travelian_test", a
TRV-TEST- reference and TEST PNR and ticket numbers; its money lives in the test ledger only (app.db.test_ledger). It is
searched only where a Super Admin has left its switch on: the admin panel and agency accounts (on by default, an agency also
needs the provider turned on for it) and the public website (off by default). Every test fare costs Rs 20 per passenger.
"""

from __future__ import annotations

import json
import secrets
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from decimal import Decimal

from sqlalchemy import text
from starlette.concurrency import run_in_threadpool

from app.core.agency_user import PartnerViewer
from app.core.test_provider import TEST_PROVIDER, is_test_reference
from app.db import agencies, issuance as issuance_store, supplier_bookings, test_ledger
from app.db.supplier_bookings import _event
from app.schemas.live_flights import FlightMoney, FlightView, HoldView, ItineraryFareView, ItineraryLegFare, ItineraryView
from app.services import baggage, suppliers
from app.vendors.flights.southair import normalize
from app.vendors.flights.travelian_test import fares as demo

NAME = TEST_PROVIDER


async def available(viewer) -> bool:
    """Whether this viewer may search, price or hold test fares now: the Super Admin's switch of the viewer's surface (admin panel,
    agency accounts, website) is on and, for an agency, the provider is turned on for it (travelian#432). A partner machine never."""
    await suppliers.current()
    if isinstance(viewer, PartnerViewer) or not suppliers.visible_to(TEST_PROVIDER, viewer):
        return False
    return await run_in_threadpool(test_ledger.ready)


# ---------- search ----------

def _segment(direction: str, flight: demo.Flight, fare: demo.Fare, leg: int = 0) -> dict:
    return {**({"leg": leg} if leg else {}),
            "direction": direction, "origin": flight.origin, "destination": flight.destination,
            "airline_code": flight.airline_code, "airline_name": flight.airline_name, "flight_number": flight.flight_number,
            "departure_local": flight.departure_local, "arrival_local": flight.arrival_local,
            "duration_minutes": flight.duration_minutes, "stops": flight.stops, "stop_cities": list(flight.stop_cities),
            "fare_name": fare.name, "baggage": fare.baggage.short(), "baggage_parts": baggage.to_dict(fare.baggage), "meal": fare.meal}


def _ref(session, direction: str, flight: demo.Flight, fare: demo.Fare, leg: int = 0):
    from app.services.live_flights import FareRef

    return FareRef(direction, f"{flight.origin}{flight.destination}", flight.signature, fare.name, "",
                   normalize.Amount(Decimal(fare.adult_minor) / 100, "PKR"), _segment(direction, flight, fare, leg),
                   provider=TEST_PROVIDER, channel=session.channel, agency_id=session.agency_id, leg=leg)


def _flight_view(flight: demo.Flight, views: list) -> FlightView:
    from app.services.live_flights import segment_views

    return FlightView(id=secrets.token_urlsafe(9), airline_code=flight.airline_code, airline_name=flight.airline_name,
                      flight_number=flight.flight_number, departure_local=flight.departure_local, arrival_local=flight.arrival_local,
                      duration_minutes=flight.duration_minutes, stops=flight.stops, stop_cities=list(flight.stop_cities),
                      segments=segment_views(flight.segments), fares=views)


def _priced(session, refs: list, adult_minor: int):
    """(selling per adult, rows per traveler type) with the same pricing rules as any fare."""
    from app.services import live_flights

    # travelian#432: Rs 20 per passenger exactly. No markup, no pricing rule and no agency rule is ever added to a test fare, and
    # this price is never a discount on a real one: only a fare of this provider reaches this function.
    counts = live_flights.passenger_counts(session.request)
    costs = demo.cost_each(adult_minor)
    return live_flights.sell(adult_minor, exact=True), live_flights.selling_by_type(counts, costs, exact=True)


def _money(minor: int) -> FlightMoney:
    return FlightMoney(amount_minor=minor, currency="PKR")


def _passenger_prices(rows) -> list:
    from app.schemas.live_flights import PassengerPrice

    return [PassengerPrice(type=kind, count=number, selling_each=_money(each)) for kind, number, each in rows]


def add_to_search(session, viewer, flights_by_direction: dict, itineraries: list) -> None:
    """The test flights of this search: one-way and round trip as flights per direction, multi-city as itineraries."""
    from app.schemas.live_flights import FareView

    request = session.request
    supplier = TEST_PROVIDER if viewer.visibility.supplier_names else None
    if request.legs:
        per_leg = [demo.flights(leg.origin, leg.destination, leg.departure_date, len(request.legs), number)
                   for number, leg in enumerate(request.legs)]
        for offers in zip(*per_leg):
            options = []
            for choice in range(len(offers[0].fares)):
                refs, fare_ids = [], []
                chosen = [flight.fares[choice] for flight in offers]
                for number, (flight, fare) in enumerate(zip(offers, chosen), start=1):
                    fare_id = secrets.token_urlsafe(12)
                    session.fares[fare_id] = _ref(session, "outbound", flight, fare, leg=number)
                    refs.append(session.fares[fare_id])
                    fare_ids.append(fare_id)
                total = sum(fare.adult_minor for fare in chosen)
                selling, rows = _priced(session, refs, total)
                view = ItineraryFareView(
                    id=secrets.token_urlsafe(12), fare_ids=fare_ids, name=chosen[0].name, test=True, supplier=supplier,
                    legs=[ItineraryLegFare(name=fare.name, baggage=fare.baggage.short(), baggage_detail=fare.baggage.detail())
                          for fare in chosen],
                    selling_price=_money(selling) if selling is not None else None,
                    total_price=_money(sum(n * each for _, n, each in rows)) if rows else None,
                    passenger_prices=_passenger_prices(rows) if rows else None,
                    supplier_cost=_money(total) if viewer.visibility.cost_and_margin else None)
                options.append(view)
            itineraries.insert(0, ItineraryView(id=secrets.token_urlsafe(9), fares=options,
                                                flights=[_flight_view(flight, []) for flight in offers]))
        return
    trips = [("outbound", request.origin, request.destination, request.departure_date)]
    if request.return_date:
        trips.append(("return", request.destination, request.origin, request.return_date))
    for number, (direction, origin, destination, day) in enumerate(trips):
        for flight in demo.flights(origin, destination, day, len(trips), number):
            views = []
            for fare in flight.fares:
                fare_id = secrets.token_urlsafe(12)
                session.fares[fare_id] = _ref(session, direction, flight, fare)
                selling, rows = _priced(session, [session.fares[fare_id]], fare.adult_minor)
                views.append(FareView(
                    id=fare_id, name=fare.name, meal=fare.meal, baggage=fare.baggage.short(), baggage_detail=fare.baggage.detail(),
                    test=True, supplier=supplier,
                    selling_price=_money(selling) if selling is not None else None,
                    total_price=_money(sum(n * each for _, n, each in rows)) if rows else None,
                    passenger_prices=_passenger_prices(rows) if rows else None,
                    supplier_cost=_money(fare.adult_minor) if viewer.visibility.cost_and_margin else None))
            flights_by_direction[direction].append((flight.departure_local, _flight_view(flight, views)))


def without_test(view):
    """A search answer without its test fares (for the fare calendar, which keeps the lowest price of a search)."""
    if not any(fare.test for journey in view.journeys for flight in journey.flights for fare in flight.fares):
        return view
    journeys = []
    for journey in view.journeys:
        flights = [flight.model_copy(update={"fares": [f for f in flight.fares if not f.test]}) for flight in journey.flights]
        journeys.append(journey.model_copy(update={"flights": [flight for flight in flights if flight.fares]}))
    return view.model_copy(update={"journeys": journeys})


# ---------- reprice and hold ----------

def price_selection(request, wanted: list) -> tuple[list, str, list[tuple[str, int, int]], dict]:
    """The same fares at their price; a "TEST Price change" fare costs more when checked again."""
    step = Decimal(demo.PRICE_STEP_MINOR) / 100
    fresh = [replace(ref, adult_total=normalize.Amount(ref.adult_total.value + step, "PKR")) if ref.fare_code == demo.PRICE_CHANGE else ref
             for ref in wanted]
    each = demo.cost_each(int(sum(ref.adult_total.value for ref in fresh) * 100))
    priced = [(kind, number, each[kind]) for kind, number in (("ADT", request.adults), ("CHD", request.children), ("INF", request.infants))
              if number]
    return fresh, "PKR", priced, {}


def is_test_quote(quote_id: str, user_id: str) -> bool:
    from app.services.live_flights import get_quote

    quote = get_quote(quote_id, user_id)
    return quote is not None and quote.provider == TEST_PROVIDER


async def hold(request, viewer, quote, warnings) -> HoldView:
    """A test hold: saved like any hold, with no supplier call."""
    from app.services import flight_holds

    scenarios = [ref.fare_code for ref in quote.refs]
    minutes = demo.SHORT_HOLD_MINUTES if demo.HOLD_EXPIRES in scenarios else demo.HOLD_MINUTES
    expires = datetime.now(timezone.utc) + timedelta(minutes=minutes)
    pnr = "TEST" + secrets.token_hex(3).upper()
    selling_each = {kind: selling for kind, _, _, selling in quote.passengers}
    cost_each = {kind: cost for kind, _, cost, _ in quote.passengers}
    reference = await run_in_threadpool(lambda: supplier_bookings.save_hold(
        provider=TEST_PROVIDER, pnr=pnr, supplier_ref=f"TEST-{secrets.token_hex(8)}", hold_expires_at=expires, currency=quote.currency,
        selling_total_minor=quote.selling_total_minor, supplier_total_minor=quote.supplier_total_minor,
        supplier_response={"test_fares": scenarios, "search": quote.request.model_dump(mode="json")},
        actor_user_id=flight_holds.actor(viewer), customer=flight_holds._customer(request),
        travelers=[replace(t, selling_minor=selling_each.get(t.passenger_type), cost_minor=cost_each.get(t.passenger_type))
                   for t in flight_holds._travelers(request)],
        itinerary=[ref.segment for ref in quote.refs if ref.segment], reference_prefix="TRV-TEST-", fare_breakdown=quote.fare_breakdown(),
        audit={"provider": TEST_PROVIDER, "pnr": pnr, "selling_total_minor": quote.selling_total_minor, "currency": quote.currency}))
    view = HoldView(booking_id=reference, pnr=pnr, time_limit=expires,
                    selling_total=_money(quote.selling_total_minor), warnings=warnings, saved_people=[])
    if viewer.visibility.cost_and_margin:
        view.supplier_cost = _money(quote.supplier_total_minor)
        view.profit = _money(quote.selling_total_minor - quote.supplier_total_minor)
    return view


# ---------- issue ----------

def _row(reference: str):
    with agencies.application_engine().begin() as connection:
        return connection.execute(text(
            "SELECT id, pnr, provider_id, booking_status, issuance_status, supplier_ref, supplier_response FROM bookings WHERE reference = :r"),
            {"r": reference}).mappings().one_or_none()


def ticket_numbers(traveler_types: list[tuple[int, str]]) -> dict[int, str]:
    return {position: f"TEST{secrets.randbelow(10**10):010d}" for position, _ in traveler_types}


async def issue(reference: str, viewer, now: datetime, margin_seconds: int) -> tuple[str, str, str, dict[int, str]]:
    """(result, issuance status, message, tickets). The fare name picks the outcome."""
    target = await run_in_threadpool(issuance_store.claim, reference, viewer.user_id, now, margin_seconds)
    previous = target.issuance_status
    response = (await run_in_threadpool(_row, reference))["supplier_response"] or {}
    scenarios = response.get("test_fares") or []
    if demo.ISSUE_FAILS in scenarios:
        await run_in_threadpool(issuance_store.release, target, viewer.user_id, previous, "issuance_failed",
                                {"supplier": TEST_PROVIDER, "supplier_error": "not_ok"})
        return "not_issued", previous, "Test: issuing failed. Nothing was issued, so you can try again.", {}
    if demo.ISSUE_UNKNOWN in scenarios:
        await run_in_threadpool(issuance_store.release, target, viewer.user_id, "unknown", "issuance_unknown",
                                {"supplier": TEST_PROVIDER, "reason_code": "test_unclear"})
        return "unknown", "unknown", "Test: the ticket's status is unknown. Check with the supplier or resolve it.", {}
    tickets = ticket_numbers(target.traveler_types)
    await run_in_threadpool(issuance_store.mark_issued, target, viewer.user_id, tickets, "issuance_issued",
                            {"supplier": TEST_PROVIDER, "supplier_answer": "ok"})
    return "issued", "issued", "Test ticket issued. It isn't a real ticket.", tickets


# ---------- cancel ----------

def view(reference: str, supplier_names: bool) -> dict | None:
    """The booking page's supplier block (supplier-names permission only), with Cancel while it is held."""
    if not supplier_names or not is_test_reference(reference):
        return None
    row = _row(reference)
    if row is None or row["provider_id"] != TEST_PROVIDER:
        return None
    cancel = (row["supplier_response"] or {}).get("supplier_cancel") or {}
    return {"supplier": "Travelian Test", "booking_id": row["supplier_ref"], "order_ref": None,
            "cancel_state": cancel.get("state", "none"), "cancel_message": None, "cancel_at": cancel.get("at"), "status_at_supplier": None,
            "can_cancel": row["booking_status"] == "held" and row["issuance_status"] in ("not_issued", "requested"), "can_rehold": False}


def _cancel(reference: str, actor: str | None) -> dict:
    from app.services.sooperfare_bookings import SupplierCancelError

    with agencies.application_engine().begin() as connection:
        row = connection.execute(text(
            "SELECT id, booking_status, issuance_status FROM bookings WHERE reference = :r AND provider_id = :p FOR UPDATE"),
            {"r": reference, "p": TEST_PROVIDER}).mappings().one_or_none()
        if row is None:
            raise SupplierCancelError(404, "Booking not found.", "not_found")
        if row["booking_status"] != "held" or row["issuance_status"] not in ("not_issued", "requested"):
            raise SupplierCancelError(409, "Only a held booking that isn't issued can be cancelled.", "not_held")
        state = {"state": "confirmed", "at": datetime.now(timezone.utc).isoformat()}
        connection.execute(text(
            "UPDATE bookings SET booking_status = 'cancelled', supplier_response = COALESCE(supplier_response, '{}'::jsonb)"
            " || jsonb_build_object('supplier_cancel', CAST(:c AS jsonb)), updated_at = now(), revision = revision + 1 WHERE id = :b"),
            {"c": json.dumps(state), "b": row["id"]})
        _event(connection, row["id"], actor, "supplier_cancel_confirmed", {"supplier": TEST_PROVIDER})
    return state


async def cancel(reference: str, actor: str | None) -> dict:
    return await run_in_threadpool(_cancel, reference, actor)


async def check(reference: str, actor: str | None) -> dict:
    """There is no supplier to ask: nothing changes."""
    return {"state": "none"}
