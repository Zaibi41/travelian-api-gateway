"""gateway#102: what a booking keeps of its price; gateway#104: the cabin of each stored flight."""

import json
from pathlib import Path

from app.services import live_flights
from app.vendors.flights.kyte import normalize as ky
from app.vendors.flights.sooperfare import normalize as sf

FIX = Path(__file__).parent / "sooperfare" / "fixtures"


def quote(**values):
    base = dict(id="q", user_id="u", request=None, nld="", refs=[], currency="PKR", supplier_total_minor=90, selling_total_minor=100,
                passengers=[], expires_at=0)
    return live_flights.Quote(**{**base, **values})


def test_only_what_pricing_and_supplier_gave_is_kept():
    assert quote().fare_breakdown() == {"booked_minor": 100}
    full = quote(old_total_minor=95, base_total_minor=60, discount_minor=5, supplier_context={"parts": {"taxes": 7}})
    assert full.fare_breakdown() == {"booked_minor": 100, "searched_minor": 95, "base_fare_minor": 60, "discount_minor": 5,
                                     "supplier_taxes_minor": 7}
    assert full.fare_breakdown({"parts": {"fees": 3}})["supplier_fees_minor"] == 3  # the price check at the hold wins


def test_sooperfare_quote_parts_are_the_suppliers_own():
    parsed = sf.parse_quote(json.loads((FIX / "quote_return_PA.json").read_text()))
    # Two flights, adults and a child: taxes 4290 + 2145 each way; fees 17750 + 8875; no surcharge, no service charges.
    assert parsed.parts == {"taxes": 1_287_000, "fees": 5_325_000, "service_charges": 0}


def test_a_part_one_row_does_not_send_is_left_out():
    answer = json.loads((FIX / "quote_return_PA.json").read_text())
    del answer["data"]["providers"][0]["legs"][1]["fare"]["passenger_fares"][0]["taxes"]
    assert set(sf.parse_quote(answer).parts) == {"fees", "service_charges"}


def test_cabin_only_when_every_flight_says_one():
    assert live_flights._cabin([{"cabin": "economy"}, {"cabin": "economy"}]) == {"cabin_class": "economy"}
    assert live_flights._cabin([{"cabin": "economy"}, {"cabin": "business"}]) == {"cabin_class": "economy / business"}
    assert live_flights._cabin([{"cabin": "economy"}, {"cabin": None}]) == {}
    assert live_flights._cabin([]) == {}


def test_sooperfare_stored_flight_has_the_cabin_under_a_key_documents_do_not_read():
    [result] = sf.parse_search(json.loads((FIX / "search_PA.json").read_text()), "KHI", two_way=False)
    flight = result.options[0].flights[0]
    stored = live_flights._sf_segment("outbound", flight, flight.fares[0])
    assert stored["cabin_class"] == "economy" and "cabin" not in stored


def test_kyte_cabin_comes_from_the_offers_fares():
    offer = {"fares": {"a": {"cabinType": "premiumEconomy"}, "b": {"cabinType": "premiumEconomy"}}}
    assert ky._cabin(offer) == "premium_economy"
    assert ky._cabin({"fares": {"a": {}}}) is None and ky._cabin({}) is None
