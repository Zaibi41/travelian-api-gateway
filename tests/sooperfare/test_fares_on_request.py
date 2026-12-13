"""Fares on request (Flynas, read live 30 Nov 2026): the search answer's options are priced by one more call each."""

import asyncio
import copy
from unittest.mock import AsyncMock, patch

import pytest

from app.services import live_flights
from app.vendors.flights.sooperfare import normalize
from app.vendors.flights.sooperfare.client import SooperfareError
from tests.sooperfare.test_flows import REQUEST, fake_sf, load, reprice, search, setup  # noqa: F401 - setup: shared autouse fixture


def legs_of(answer):
    return [leg for provider in answer["data"]["providers"] for leg in provider["legs"]]


def on_request_search():
    answer = load("search_PA")
    for leg in legs_of(answer):
        leg["fares_on_request"] = True
        for flight in leg["flights"]:
            flight["marketing_carrier"] = {"name": "Nas Air", "iata": "XY"}
            for segment in flight.get("segments") or []:  # as Flynas sends them: XY flight numbers
                segment["flight_number"] = "XY" + str(segment.get("flight_number") or "")[2:]
    return answer


def fares_answer(search_ref, leg_ref):
    answer = on_request_search()
    for provider in answer["data"]["providers"]:
        provider["legs"] = [leg for leg in provider["legs"] if leg["ref_id"] == leg_ref]
        for leg in provider["legs"]:
            for flight in leg["flights"]:
                flight["fares"] = [{**flight["fares"][0], "ref_id": "bundle", "name": "Light", "signature": "Light|Q|0", "is_refundable": False}]
    return answer


def flynas(fares=None):
    sf = fake_sf()
    sf.availability = AsyncMock(return_value=["XY"])
    sf.search = AsyncMock(side_effect=lambda **_: on_request_search())
    sf.fares = AsyncMock(side_effect=fares or fares_answer)
    return sf


def test_flynas_is_shown_with_its_bundle_fares():
    view, sf = search(sf=flynas())
    [outbound] = view.journeys
    assert [f.airline_name for f in outbound.flights] == ["Flynas", "Flynas"]
    assert [fare.name for f in outbound.flights for fare in f.fares] == ["Light", "Light"]
    assert all(fare.refundable is False and fare.selling_price for f in outbound.flights for fare in f.fares)
    assert sf.fares.await_count == len(legs_of(on_request_search()))


def test_reprice_asks_for_the_fares_again_and_quotes_the_bundle():
    view, _ = search(sf=flynas())
    sf = flynas()
    quote = copy.deepcopy(load("quote_PA"))
    for leg in legs_of(quote):
        leg["fare"]["signature"] = "Light|Q|0"
    sf.quote = AsyncMock(return_value=quote)
    assert reprice(view, sf=sf).selling_total.amount_minor > 0
    assert sf.quote.await_args.args[1][0][2] == "bundle"


def test_an_option_that_cant_be_priced_is_left_out_and_the_rest_stay():
    first = legs_of(on_request_search())[0]["ref_id"]

    def fares(search_ref, leg_ref):
        if leg_ref == first:
            raise SooperfareError("timeout")
        return fares_answer(search_ref, leg_ref)

    view, _ = search(sf=flynas(fares))
    assert len(view.journeys[0].flights) == 1


@pytest.mark.parametrize("change", ["search", "flight"])
def test_an_answer_for_another_search_or_flight_is_never_used(change):
    def fares(search_ref, leg_ref):
        answer = fares_answer(search_ref, leg_ref)
        if change == "search":
            answer["data"]["ref_id"] = "other"
        else:
            legs_of(answer)[0]["flights"][0]["signature"] = "OTHER"
        return answer

    view, _ = search(sf=flynas(fares))
    assert view.journeys[0].flights == []


def test_a_slow_pricing_call_does_not_fail_the_search():
    async def slow(search_ref, leg_ref):
        await asyncio.sleep(5)

    sf = flynas()
    sf.fares = slow
    with patch.object(live_flights, "ON_REQUEST_SECONDS", 0.05):
        view, _ = search(sf=sf)
    assert view.status == "complete" and view.journeys[0].flights == []


def test_airlines_with_their_fares_in_the_search_need_no_extra_call():
    assert normalize.on_request(load("search_PA")) == []
    _, sf = search()
    assert sf.fares.await_count == 0 if isinstance(sf.fares, AsyncMock) else not sf.fares.called
