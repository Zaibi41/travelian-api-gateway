"""Multi-city (SooperFare): legs in the search, itineraries in the answer, every flight's fare booked together.

SooperFare's multi_city answer has the shape of its return answer (one option = one flight per leg, read live
8 December 2026), so the real return fixture (KHI-LHE 10 Dec, LHE-KHI 15 Dec, 2 adults + 1 child) stands in for it."""

import asyncio
import copy
from datetime import date

import pytest
from pydantic import ValidationError

from app.schemas.flights import FlightSearchRequest
from app.services import duplicate_bookings, live_flights
from app.vendors.flights.sooperfare import normalize
from app.vendors.flights.sooperfare.client import search_body
from tests.sooperfare.test_flows import ADMIN, STAFF, fake_sf, setup  # noqa: F401  (setup: autouse fixture)

LEGS = [{"origin": "KHI", "destination": "LHE", "departure_date": "2026-12-10"},
        {"origin": "LHE", "destination": "KHI", "departure_date": "2026-12-15"}]
REQUEST = FlightSearchRequest(legs=LEGS, adults=2, children=1)


def run(viewer=ADMIN, sf=None, request=REQUEST):
    sf = sf or fake_sf(search="search_return_PA", quote="quote_return_PA")
    return asyncio.run(live_flights.search(request, viewer, sooperfare_factory=lambda: sf)), sf


def test_the_request_takes_legs_in_order_and_the_first_flight_is_the_trip():
    assert (REQUEST.origin, REQUEST.destination, REQUEST.departure_date) == ("KHI", "LHE", date(2026, 12, 10))
    assert REQUEST.multi_city and [leg.destination for leg in REQUEST.trip_legs()] == ["LHE", "KHI"]
    for bad in ({"legs": [LEGS[1], LEGS[0]]},  # back in time
                {"legs": LEGS, "return_date": "2026-12-20"},
                {"legs": [LEGS[0]]},  # one flight is not multi-city
                {"legs": [LEGS[0], {"origin": "LHE", "destination": "LHE", "departure_date": "2026-12-15"}]},
                {"legs": LEGS, "origin": "ISB"}):
        with pytest.raises(ValidationError):
            FlightSearchRequest(**bad)
    plain = FlightSearchRequest(origin="KHI", destination="LHE", departure_date="2026-12-10", return_date="2026-12-15")
    assert not plain.multi_city and [(leg.origin, leg.destination) for leg in plain.trip_legs()] == [("KHI", "LHE"), ("LHE", "KHI")]


def test_sooperfare_is_asked_for_a_multi_city_trip_with_every_flight():
    body = search_body(origin="KHI", destination="LHE", departure=date(2026, 12, 10), return_date=None, adults=1, children=0,
                       infants=0, cabin="economy", trip=[("KHI", "LHE", date(2026, 12, 10)), ("LHE", "DXB", date(2026, 12, 12))])
    assert body["trip_type"] == "multi_city"
    assert body["legs"] == [{"from": "KHI", "to": "LHE", "date": "2026-12-10", "return": None},
                            {"from": "LHE", "to": "DXB", "date": "2026-12-12", "return": None}]


def test_multi_city_answers_itineraries_priced_for_the_whole_trip():
    view, sf = run()
    assert view.status == "complete" and view.journeys == [] and view.itineraries
    assert sf.search.await_args.kwargs["trip"] == [("KHI", "LHE", date(2026, 12, 10)), ("LHE", "KHI", date(2026, 12, 15))]
    first = view.itineraries[0]
    assert [f.flight_number for f in first.flights] == ["PA400", "PA401"] and all(f.fares == [] for f in first.flights)
    # Every fare of flight 1 with every fare of flight 2 (3 x 3), as SooperFare lets you choose per flight; cheapest first.
    assert len(first.fares) == 9 and first.fares[0].name == "Value" and "Value + Flexi" in [fare.name for fare in first.fares]
    totals = [fare.total_price.amount_minor for fare in first.fares]
    assert totals == sorted(totals)
    # A flight's fare keeps one ID in every combination, so a page can tell which fare is chosen on each flight.
    by_first = {}
    for fare in first.fares:
        by_first.setdefault(fare.fare_ids[0], set()).add(fare.legs[0].name)
    assert len(by_first) == 3 and all(len(names) == 1 for names in by_first.values())
    value = first.fares[0]
    assert len(value.fare_ids) == 2 and [leg.name for leg in value.legs] == ["Value", "Value"]
    # Adults: (21,390 + 23,270) each with the 2% markup, + the Rs 20 platform fee shared by the 2 adults; child: (18,798 + 20,208).
    adult = live_flights.sell(2_139_000 + 2_327_000) + 1000
    child = live_flights.sell(1_879_800 + 2_020_800)
    assert value.selling_price.amount_minor == adult
    assert value.total_price.amount_minor == 2 * adult + child
    assert value.supplier_cost.amount_minor == 2_139_000 + 2_327_000 and value.supplier == "sooperfare"
    totals = [itinerary.fares[0].total_price.amount_minor for itinerary in view.itineraries]
    assert totals == sorted(totals)


def test_staff_without_permissions_see_no_supplier_or_cost_and_the_website_gets_no_ids_inside():
    view, _ = run(STAFF)
    fare = view.itineraries[0].fares[0]
    assert fare.supplier is None and fare.supplier_cost is None
    text = view.model_dump_json()
    assert "Value|EV|1" not in text and "KHILHEPAPA400" not in text


def test_booking_an_itinerary_quotes_its_option_with_every_flight_at_the_price_shown():
    view, sf = run()
    value = view.itineraries[0].fares[0]
    priced = asyncio.run(live_flights.reprice(view.search_id, value.fare_ids, ADMIN, sooperfare_factory=lambda: sf))
    assert priced.price_changed is False and priced.selling_total.amount_minor == value.total_price.amount_minor
    search_ref, legs = sf.quote.await_args.args
    assert len(legs) == 2
    quote = live_flights.get_quote(priced.quote_id, ADMIN.user_id)
    assert [(ref.leg, ref.segment["leg"], ref.segment["flight_number"]) for ref in quote.refs] == [(1, 1, "PA400"), (2, 2, "PA401")]


def test_a_selection_must_be_one_fare_per_flight_in_order():
    view, sf = run()
    ids = view.itineraries[0].fares[0].fare_ids
    for wrong in ([ids[0]], [ids[1], ids[0]]):
        with pytest.raises(live_flights.RepriceError) as error:
            asyncio.run(live_flights.reprice(view.search_id, wrong, ADMIN, sooperfare_factory=lambda: sf))
        assert error.value.code == "invalid_selection"


def test_southair_kyte_and_hitit_are_not_asked_for_multi_city():
    calls = []

    def southair():
        calls.append("southair")
        raise AssertionError("Southair has no multi-city search")

    sf = fake_sf(search="search_return_PA")
    view = asyncio.run(live_flights.search(REQUEST, ADMIN, client_factory=southair, sooperfare_factory=lambda: sf))
    assert calls == [] and {p.name for p in view.providers} == {"sooperfare"}


def fare(ref, name, price, combinable=()):
    return normalize.Fare(ref_id=ref, signature=f"{name}|{ref}", name=name, currency="PKR", per_type={"ADT": (1, price)},
                          combinable=tuple(combinable))


def flight(signature, *fares):
    return normalize.Flight(ref_id=signature, signature=signature, origin="A", destination="B", airline_code="TK", airline_name="Turkish",
                            logo=None, flight_number=signature, departure_local=None, arrival_local=None, duration_minutes=None,
                            stops=0, stop_cities=[], segments=[], fares=list(fares))


def test_any_fare_per_flight_within_sooperfares_combinability_list():
    first = flight("F1", fare("a1", "Eco Fly", 100, combinable=["b2"]), fare("a2", "Extra Fly", 150))
    second = flight("F2", fare("b1", "Eco Fly", 50), fare("b2", "Eco Fly", 80), fare("b3", "Extra Fly", 90))
    combos = [[f.ref_id for f in combo] for combo in live_flights._combinations([first, second])]
    # a1 may only go with b2 (its list); a2 (no list) with any fare of flight 2. Cheapest trip first.
    assert combos == [["a1", "b2"], ["a2", "b1"], ["a2", "b2"], ["a2", "b3"]]
    lonely = flight("F3", fare("c1", "Business", 500))
    assert [[f.ref_id for f in combo] for combo in live_flights._combinations([second, lonely])] == [["b1", "c1"], ["b2", "c1"], ["b3", "c1"]]


def test_combinations_are_capped_cheapest_first():
    many = [flight(f"F{n}", *(fare(f"{n}{k}", f"Fare {k}", 100 + k) for k in range(4))) for n in range(4)]  # 4^4 = 256
    combos = live_flights._combinations(many)
    assert len(combos) == live_flights.MAX_COMBINATIONS and [f.ref_id for f in combos[0]] == ["00", "10", "20", "30"]


def test_each_flight_of_a_multi_city_booking_is_its_own_journey_for_double_bookings():
    assert duplicate_bookings.trip_journeys(REQUEST) == {("KHI", "LHE", "2026-12-10"), ("LHE", "KHI", "2026-12-15")}
    stored = [{"direction": "outbound", "leg": 1, "origin": "KHI", "destination": "LHE", "departure_local": "2026-12-10T08:00"},
              {"direction": "outbound", "leg": 2, "origin": "LHE", "destination": "KHI", "departure_local": "2026-12-15T11:15"}]
    assert duplicate_bookings.itinerary_journeys(stored) == {("KHI", "LHE", "2026-12-10"), ("LHE", "KHI", "2026-12-15")}


def test_the_website_cache_and_fare_calendar_keep_multi_city_apart():
    from app.services import public_booking

    view, _ = run()
    public_booking._fares_by_date.clear()
    public_booking._remember_lowest(REQUEST, view)
    assert public_booking._fares_by_date == {}  # a whole-trip price is not the first flight's one-way fare


def test_a_different_fare_on_each_flight_is_quoted_at_the_price_shown():
    view, sf = run()
    mixed = next(fare for fare in view.itineraries[0].fares if fare.name == "Value + Flexi")
    # SooperFare's quote for that choice: the return leg is Flexi (Rs 49,360 for 2 adults, Rs 21,265 for the child).
    answer = copy.deepcopy(sf.quote.return_value)
    back = answer["data"]["providers"][0]["legs"][1]["fare"]
    back.update(signature="Flexi|EF|1", name="Flexi")
    for row in back["passenger_fares"]:
        row["total_price"] = 49360 if row["traveler_type"] == "adult" else 21265
    sf.quote.return_value = answer
    priced = asyncio.run(live_flights.reprice(view.search_id, mixed.fare_ids, ADMIN, sooperfare_factory=lambda: sf))
    assert priced.price_changed is False and priced.selling_total.amount_minor == mixed.total_price.amount_minor
    quote = live_flights.get_quote(priced.quote_id, ADMIN.user_id)
    assert [ref.segment["fare_name"] for ref in quote.refs] == ["Value", "Flexi"]


def test_each_flight_has_its_part_of_the_price_and_the_parts_add_up():
    """A page can show a fare per direction (KHI-LHE on its own): the return is its own supplier price with the 2%
    markup; the first flight carries the rest (the platform fee share), so the parts add up to the trip price."""
    view, _ = run()
    value = view.itineraries[0].fares[0]
    out, back = value.legs
    assert back.selling_price.amount_minor == live_flights._with_percent_markup(2_327_000)
    assert out.selling_price.amount_minor + back.selling_price.amount_minor == value.selling_price.amount_minor
    # All travelers (2 adults + 1 child): the return's own adult and child prices; the first flight the rest.
    assert back.total_price.amount_minor == 2 * live_flights._with_percent_markup(2_327_000) + live_flights._with_percent_markup(2_020_800)
    assert out.total_price.amount_minor + back.total_price.amount_minor == value.total_price.amount_minor
    for fare in view.itineraries[0].fares:
        assert sum(leg.selling_price.amount_minor for leg in fare.legs) == fare.selling_price.amount_minor
        assert sum(leg.total_price.amount_minor for leg in fare.legs) == fare.total_price.amount_minor
