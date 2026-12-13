"""Issue 322: SooperFare's option carrier can be the airline that issues the ticket, not the one flown (LHE-IST 30 Dec
2026: TK715 also sold on PIA stock, option carrier PK, segment TK). The card is listed under the airline flown, so the
website merges it with the other TK715 card and the Turkish Airlines filter shows it. Pricing rules still see PK."""

import copy

from app.services import live_flights
from tests.sooperfare.test_flows import ADMIN, load, search, setup  # noqa: F401  (setup: autouse fixture)
from tests.sooperfare.test_repeated_flight import sf_with


def plated_on(answer, carrier):
    """The first flight's option says another carrier; its segments keep their own airline."""
    answer = copy.deepcopy(answer)
    flight = answer["data"]["providers"][0]["legs"][0]["flights"][0]
    flight["marketing_carrier"] = {**flight.get("marketing_carrier", {}), "iata": carrier, "name": "Pakistan International Airlines"}
    for segment in flight["segments"]:
        segment["marketing_carrier"] = {"iata": "TK", "name": "Turkish Airlines"}
    return answer, flight


def test_card_is_listed_under_the_airline_flown_and_pricing_keeps_the_ticketing_airline():
    answer, flight = plated_on(load("search_PA"), "PK")
    flown = "TK"
    view, _ = search(ADMIN, sf_with(answer))
    card = view.journeys[0].flights[0]
    assert card.airline_code == flown
    assert card.airline_name == "Turkish Airlines"
    ref = live_flights._sessions[view.search_id].fares[card.fares[0].id]
    assert ref.segment["airline_code"] == "PK"  # pricing rules and booking: the option's carrier


def test_mixed_airlines_keep_the_option_carrier():
    sf_flight = type("F", (), {"airline_code": "PK", "airline_name": "PIA", "segments": [
        {"airline_code": "PK", "airline_name": "PIA", "origin": "LHE", "destination": "DXB"},
        {"airline_code": "FZ", "airline_name": "flydubai", "origin": "DXB", "destination": "IST"}]})()
    assert live_flights.sf_card_airline(sf_flight) == ("PK", "PIA")
    sf_flight.segments = [{"airline_code": "TK", "airline_name": "Turkish Airlines", "origin": "LHE", "destination": "IST"}]
    assert live_flights.sf_card_airline(sf_flight) == ("TK", "Turkish Airlines")


def test_a_segment_without_a_carrier_code_is_read_from_its_flight_number():
    """As SooperFare sent TK715 on PIA stock (issue 322): the option says PK, the segment has only its flight number."""
    sf_flight = type("F", (), {"airline_code": "PK", "airline_name": "Pakistan International Airlines", "segments": [
        {"flight_number": "TK715", "origin": "LHE", "destination": "IST", "departure_local": "2026-12-30T06:00", "arrival_local": "2026-12-30T10:30"}]})()
    assert live_flights.sf_card_airline(sf_flight) == ("TK", "Turkish Airlines")
