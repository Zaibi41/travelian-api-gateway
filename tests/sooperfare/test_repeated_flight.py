"""SooperFare can send the same flight in several options, each with its own fares (LHE-CDG Qatar, 8 December 2026:
"Economy Classic" at Rs 189,261, 206,391 and 222,181). One-way: every fare of every copy is kept on the one flight,
cheapest first; the same fare at the same price is shown once. The copies share the fare signature, so booking picks
the copy by its price."""

import asyncio
import copy
from unittest.mock import AsyncMock

import pytest

from app.services import live_flights
from app.vendors.flights.sooperfare.client import SooperfareError
from tests.sooperfare.test_flows import ADMIN, REQUEST, fake_sf, load, search, setup  # noqa: F401  (setup: autouse fixture)


def repeated_answer():
    """The real PA answer plus a third option repeating PA400 with a cheaper Value, the same Flexi again, and a dearer Xtra."""
    answer = load("search_PA")
    legs = answer["data"]["providers"][0]["legs"]
    leg = copy.deepcopy(legs[0])
    leg["ref_id"] = "leg-repeat"
    flight = leg["flights"][0]
    flight["ref_id"] = "flight-repeat"
    by_name = {fare["name"]: fare for fare in flight["fares"]}
    cheaper = copy.deepcopy(by_name["Value"])
    cheaper.update(ref_id="fare-cheaper")  # same signature, lower price (as SooperFare sends)
    cheaper["passenger_fares"][0]["total_price"] = 20050
    dearer = copy.deepcopy(by_name["Xtra"])
    dearer.update(ref_id="fare-dearer")
    dearer["passenger_fares"][0]["total_price"] = 30050
    flight["fares"] = [dearer, by_name["Flexi"], cheaper]
    legs.append(leg)
    return answer


def sf_with(answer):
    sf = fake_sf()
    sf.search = AsyncMock(return_value=answer)
    return sf


def test_one_way_keeps_every_copy_of_a_flight_cheapest_first():
    view, _ = search(ADMIN, sf_with(repeated_answer()))
    [outbound] = view.journeys
    assert [f.flight_number for f in outbound.flights] == ["PA400", "PA406"]  # the flight is still shown once
    pa400 = outbound.flights[0]
    costs = [(fare.name, fare.supplier_cost.amount_minor) for fare in pa400.fares]
    assert costs == [("Value", 2005000), ("Value", 2205000), ("Flexi", 2355000), ("Xtra", 2505000), ("Xtra", 3005000)]
    prices = [fare.total_price.amount_minor for fare in pa400.fares]
    assert prices == sorted(prices)
    assert [fare.name for fare in outbound.flights[1].fares] == ["Value", "Flexi", "Xtra"]  # not repeated: unchanged


def test_booking_the_cheaper_copy_quotes_the_option_that_holds_it():
    sf = sf_with(repeated_answer())
    view, _ = search(ADMIN, sf)
    cheapest = view.journeys[0].flights[0].fares[0]
    sf.quote = AsyncMock(side_effect=SooperfareError("stop", "stop here"))  # only which option is quoted matters
    with pytest.raises(Exception):
        asyncio.run(live_flights.reprice(view.search_id, [cheapest.id], ADMIN, sooperfare_factory=lambda: sf))
    _, choices = sf.quote.call_args.args
    assert choices == [("leg-repeat", "flight-repeat", "fare-cheaper")]


def test_booking_the_first_copy_still_quotes_the_first_option():
    sf = sf_with(repeated_answer())
    view, _ = search(ADMIN, sf)
    original = view.journeys[0].flights[0].fares[1]
    assert original.supplier_cost.amount_minor == 2205000
    sf.quote = AsyncMock(side_effect=SooperfareError("stop", "stop here"))
    with pytest.raises(Exception):
        asyncio.run(live_flights.reprice(view.search_id, [original.id], ADMIN, sooperfare_factory=lambda: sf))
    _, choices = sf.quote.call_args.args
    assert choices[0][0] == "261326fc-7654-4931-aa29-127f96b3e475"


def test_without_repeats_fares_are_cheapest_first():
    view, _ = search(ADMIN)
    assert [f.name for f in view.journeys[0].flights[0].fares] == ["Value", "Flexi", "Xtra"]
    assert REQUEST.return_date is None
