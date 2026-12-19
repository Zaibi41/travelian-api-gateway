"""Hitit Crane NDC 20.1 (PIA) in the live flight flow: the SOAP client (headers, faults, unsafe XML), the AirShopping
request and answer -> flights and fares, search alongside the other suppliers, and the price check before a request.
Answers are built to the shape of Hitit's PIA samples (IATA_AirShoppingRS 20.1) with made-up values; fake transport only."""

import asyncio
from datetime import date
from decimal import Decimal
from unittest.mock import AsyncMock, MagicMock, patch

import httpx
import pytest
from pydantic import SecretStr

from app.core.config import settings
from app.core.field_visibility import ALL, NONE, BackOfficeUser
from app.schemas.flights import FlightSearchRequest
from app.services import live_flights, suppliers
from app.vendors.flights.hitit import client as hitit
from app.vendors.flights.hitit import normalize
from app.vendors.flights.southair.client import SouthairNotConfigured

STAFF = BackOfficeUser("u2", "staff", NONE)
ADMIN = BackOfficeUser("u1", "super_admin", ALL)
ONE_WAY = FlightSearchRequest(origin="KHI", destination="ISB", departure_date="2027-01-20")
FAMILY = FlightSearchRequest(origin="KHI", destination="ISB", departure_date="2027-01-20", adults=2, children=1, infants=1)
NS = "http://www.iata.org/IATA/2015/00/2020.1/IATA_AirShoppingRQ"


def seg(seg_id, number, origin, destination, departs, arrives, duration):
    return (f"<PaxSegment><Arrival><AircraftScheduledDateTime>{arrives}</AircraftScheduledDateTime><IATA_LocationCode>{destination}</IATA_LocationCode></Arrival>"
            f"<Dep><AircraftScheduledDateTime>{departs}</AircraftScheduledDateTime><IATA_LocationCode>{origin}</IATA_LocationCode></Dep>"
            f"<Duration>{duration}</Duration><MarketingCarrierInfo><CarrierDesigCode>PK</CarrierDesigCode><CarrierName>PAKISTAN AIRLINES</CarrierName>"
            f"<MarketingCarrierFlightNumberText>{number}</MarketingCarrierFlightNumberText></MarketingCarrierInfo>"
            f"<OperatingCarrierInfo><CarrierDesigCode>PK</CarrierDesigCode><CarrierName>PAKISTAN AIRLINES</CarrierName></OperatingCarrierInfo>"
            f"<PaxSegmentID>{seg_id}</PaxSegmentID></PaxSegment>")


def item(price, pax_ids, brand, basis, segment, bag="ServiceDef-20-KG"):
    refs = "".join(f"<PaxRefID>{p}</PaxRefID>" for p in pax_ids)
    return (f"<OfferItem><FareDetail><FareComponent><FareBasisCode>{basis}</FareBasisCode><FareTypeCode>{brand}</FareTypeCode>"
            f"<PaxSegmentRefID>{segment}</PaxSegmentRefID></FareComponent>{refs}</FareDetail><MandatoryInd>true</MandatoryInd>"
            "<OfferItemPaymentTimeLimit><PaymentTimeLimitDate><PaymentTimeLimitDateTime>2027-01-10T12:00:00</PaymentTimeLimitDateTime>"
            f"</PaymentTimeLimitDate></OfferItemPaymentTimeLimit><Price><TotalAmount CurCode=\"PKR\">{price}</TotalAmount></Price>"
            f"<Service><PaxRefID>{pax_ids[0]}</PaxRefID><ServiceAssociations><ServiceDefinitionRef><PaxSegmentRefID>{segment}</PaxSegmentRefID>"
            f"<ServiceDefinitionRefID>{bag}</ServiceDefinitionRefID></ServiceDefinitionRef></ServiceAssociations></Service></OfferItem>")


def offer(offer_id, journey, total, items):
    return (f"<Offer><JourneyOverview><JourneyPriceClass><PaxJourneyRefID>{journey}</PaxJourneyRefID></JourneyPriceClass></JourneyOverview>"
            f"<OfferID>{offer_id}</OfferID>{''.join(items)}<OwnerCode>PK</OwnerCode>"
            f"<TotalPrice><TotalAmount CurCode=\"PKR\">{total}</TotalAmount></TotalPrice></Offer>")


def answer(offers, paxs=(("ADTPax-1", "ADT"),), response_id="shop-1", extra=""):
    pax = "".join(f"<Pax><PaxID>{i}</PaxID><PTC>{t}</PTC></Pax>" for i, t in paxs)
    return (
        '<S:Envelope xmlns:S="http://schemas.xmlsoap.org/soap/envelope/"><S:Body>'
        f'<ns8:IATA_AirShoppingRS xmlns="{NS}" xmlns:ns8="http://www.iata.org/IATA/2015/00/2020.1/IATA_AirShoppingRS"><Response><DataLists>'
        "<BaggageAllowanceList>"
        "<BaggageAllowance><BaggageAllowanceID>BAG-WEIGHT-0-KG</BaggageAllowanceID><PieceAllowance><PieceWeightAllowance>"
        "<MaximumWeightMeasure>0</MaximumWeightMeasure></PieceWeightAllowance></PieceAllowance><TypeCode>Checked</TypeCode></BaggageAllowance>"
        "<BaggageAllowance><BaggageAllowanceID>BAG-WEIGHT-20-KG</BaggageAllowanceID><PieceAllowance><PieceWeightAllowance>"
        "<MaximumWeightMeasure>20</MaximumWeightMeasure></PieceWeightAllowance></PieceAllowance><TypeCode>Checked</TypeCode></BaggageAllowance>"
        "</BaggageAllowanceList>"
        f"<PaxJourneyList><PaxJourney><PaxJourneyID>J1</PaxJourneyID><PaxSegmentRefID>PK308-KHIISB</PaxSegmentRefID></PaxJourney>"
        "<PaxJourney><PaxJourneyID>J2</PaxJourneyID><PaxSegmentRefID>PK302-KHILHE</PaxSegmentRefID><PaxSegmentRefID>PK653-LHEISB</PaxSegmentRefID></PaxJourney>"
        f"</PaxJourneyList><PaxList>{pax}</PaxList><PaxSegmentList>"
        + seg("PK308-KHIISB", "308", "KHI", "ISB", "2027-01-20T16:00:00+05:00", "2027-01-20T17:55:00+05:00", "PT1H55M")
        + seg("PK302-KHILHE", "302", "KHI", "LHE", "2027-01-20T07:00:00+05:00", "2027-01-20T08:45:00+05:00", "PT1H45M")
        + seg("PK653-LHEISB", "653", "LHE", "ISB", "2027-01-20T10:00:00+05:00", "2027-01-20T11:00:00+05:00", "PT1H")
        + "</PaxSegmentList><ServiceDefinitionList>"
        "<ServiceDefinition><Name>XBAG</Name><ServiceDefinitionAssociation><BaggageAllowanceRef><BaggageAllowanceRefID>BAG-WEIGHT-0-KG</BaggageAllowanceRefID>"
        "</BaggageAllowanceRef></ServiceDefinitionAssociation><ServiceDefinitionID>ServiceDef-0-KG</ServiceDefinitionID></ServiceDefinition>"
        "<ServiceDefinition><Name>XBAG</Name><ServiceDefinitionAssociation><BaggageAllowanceRef><BaggageAllowanceRefID>BAG-WEIGHT-20-KG</BaggageAllowanceRefID>"
        "</BaggageAllowanceRef></ServiceDefinitionAssociation><ServiceDefinitionID>ServiceDef-20-KG</ServiceDefinitionID></ServiceDefinition>"
        f"</ServiceDefinitionList></DataLists><OffersGroup><CarrierOffers>{''.join(offers)}</CarrierOffers></OffersGroup>"
        f"<ShoppingResponse><ShoppingResponseRefID>{response_id}</ShoppingResponseRefID></ShoppingResponse>{extra}</Response>"
        "</ns8:IATA_AirShoppingRS></S:Body></S:Envelope>"
    )


def one_way(light="24512.00", response_id="shop-1"):
    return answer([
        offer("OF-LIGHT", "J1", light, [item(light, ["ADTPax-1"], "ECO LIGHT", "VNBAG", "PK308-KHIISB", "ServiceDef-0-KG")]),
        offer("OF-SMART", "J1", "25892.00", [item("25892.00", ["ADTPax-1"], "SMART", "VSMART", "PK308-KHIISB")]),
        offer("OF-VIA", "J2", "30000.00", [item("30000.00", ["ADTPax-1"], "SMART", "QSMART", "PK302-KHILHE")]),
    ], response_id=response_id)


def family():
    paxs = (("ADTPax-1", "ADT"), ("ADTPax-2", "ADT"), ("CHDPax-1", "CHD"), ("INFPax-1", "INF"))
    items = [item("18250.00", ["ADTPax-1", "ADTPax-2"], "ECO", "VOW1", "PK308-KHIISB"),
             item("14290.00", ["CHDPax-1"], "ECO", "VOW1CH", "PK308-KHIISB"),
             item("2070.00", ["INFPax-1"], "ECO", "VOW1IN", "PK308-KHIISB")]
    good = offer("OF-FAM", "J1", "52860.00", items)
    wrong_total = offer("OF-BAD", "J2", "99999.00", [item("30000.00", ["ADTPax-1", "ADTPax-2"], "ECO", "Q", "PK302-KHILHE")])
    return answer([good, wrong_total], paxs=paxs)


def parsed(xml: str):
    return hitit._body(xml.encode())


def fake_hitit(*answers):
    client = MagicMock()
    client.air_shopping = AsyncMock(side_effect=[parsed(a) for a in answers] if answers else [parsed(one_way())] * 5)
    return client


def southair_off():
    raise SouthairNotConfigured()


@pytest.fixture(autouse=True)
def setup():
    live_flights._quotes.clear()
    live_flights._sessions.clear()
    with patch.object(settings, "flight_markup_percent", Decimal("0")), patch.object(settings, "flight_markup_fixed_minor", 0), \
         patch.object(settings, "sooperfare_base_url", None), patch.object(settings, "kyte_api_key", None), \
         patch.object(settings, "hitit_password", None):
        yield


# ---------- request and parsing ----------

def test_request_names_each_journey_and_passenger_and_the_agency():
    body = normalize.air_shopping_envelope([("KHI", "ISB", date(2027, 1, 20)), ("ISB", "KHI", date(2027, 1, 27))],
                                           {"ADT": 2, "CHD": 1, "INF": 1}, agency="VA0000", currency="PKR").decode()
    assert body.count("<OriginDestCriteria>") == 2 and "<Date>2027-01-27</Date>" in body
    assert [body.count(f"<ns1:PTC>{t}</ns1:PTC>") for t in ("ADT", "CHD", "INF")] == [2, 1, 1]
    assert "<AgencyID>VA0000</AgencyID>" in body and "<ns1:RequestedCurCode>PKR</ns1:RequestedCurCode>" in body
    assert "<CabinTypeCode>Y</CabinTypeCode>" in body


def test_one_way_answer_becomes_flights_with_brands_baggage_and_prices():
    shopping = normalize.parse_shopping(parsed(one_way()))
    assert shopping.response_id == "shop-1"
    flights = {f.flight_number: f for f in normalize.one_way_flights(shopping, "KHI", "ISB")}
    direct = flights["PK308"]
    assert (direct.airline_name, direct.departure_local, direct.arrival_local, direct.duration_minutes, direct.stops) == (
        "Pakistan Airlines", "2027-01-20T16:00", "2027-01-20T17:55", 115, 0)
    assert [(f.name, f.each, f.baggage.short()) for f in direct.fares] == [
        ("Eco Light", {"ADT": 2451200}, "No checked bag"), ("Smart", {"ADT": 2589200}, "20 kg checked")]
    via = flights["PK302"]
    assert (via.stops, via.stop_cities, via.destination, via.duration_minutes) == (1, ("LHE",), "ISB", 240)


def test_family_offer_prices_each_type_and_a_total_that_does_not_add_up_is_left_out():
    shopping = normalize.parse_shopping(parsed(family()))
    assert [o.offer_id for o in shopping.offers] == ["OF-FAM"]
    fare = shopping.offers[0]
    assert fare.each == {"ADT": 1825000, "CHD": 1429000, "INF": 207000} and fare.total_minor == 5286000
    assert fare.passengers == (("ADT", "ADTPax-1"), ("ADT", "ADTPax-2"), ("CHD", "CHDPax-1"), ("INF", "INFPax-1"))


def test_unusable_answers_give_no_flights():
    assert normalize.parse_shopping(None).offers == ()
    no_offers = answer([], extra="<Errors><Error><Code>NO_AVAIL</Code></Error></Errors>")
    shopping = normalize.parse_shopping(parsed(no_offers))
    assert shopping.offers == () and shopping.errors == ("NO_AVAIL",)


# ---------- client ----------

def test_client_sends_the_operation_and_credentials_in_headers_and_maps_errors():
    seen = []

    def handler(request: httpx.Request):
        seen.append(request)
        return httpx.Response(200, text=one_way())

    client = hitit.HititClient("https://uat.example/CraneNDCService", "VA0000", SecretStr("pw-test"), 5, transport=httpx.MockTransport(handler))
    root = asyncio.run(client.air_shopping(b"<x/>"))
    assert hitit.local(root.tag) == "IATA_AirShoppingRS"
    request = seen[0]
    assert request.headers["soapaction"] == "cranendc/doAirShopping"
    assert (request.headers["username"], request.headers["password"]) == ("VA0000", "pw-test")

    fault = ('<S:Envelope xmlns:S="http://schemas.xmlsoap.org/soap/envelope/"><S:Body><S:Fault><faultcode>S:Server</faultcode>'
             "<faultstring>secret detail</faultstring></S:Fault></S:Body></S:Envelope>")
    for status, text, code in ((500, fault, "doAirShopping_failed"), (401, "", "unauthorized"), (200, "not xml", "doAirShopping_failed"),
                               (200, '<!DOCTYPE x [<!ENTITY a "aaaa">]>' + one_way(), "doAirShopping_failed")):
        failing = hitit.HititClient("https://uat.example/x", "u", SecretStr("p"), 5,
                                    transport=httpx.MockTransport(lambda r, s=status, t=text: httpx.Response(s, text=t)))
        with pytest.raises(hitit.HititError) as error:
            asyncio.run(failing.air_shopping(b"<x/>"))
        assert error.value.error_code == code and "secret" not in error.value.public_message
    with pytest.raises(hitit.HititNotConfigured):
        hitit.HititClient("https://uat.example/x", "u", None)


def test_unsafe_or_oversized_xml_is_refused_in_any_encoding():
    bomb = '<?xml version="1.0"?><!DOCTYPE x [<!ENTITY a "aaaa"><!ENTITY b "&a;&a;&a;">]><x>&b;</x>'
    assert hitit._body(bomb.encode()) is None
    # A UTF-16 document hides "<!DOCTYPE" from any byte search; the parser itself refuses it.
    utf16 = '<?xml version="1.0" encoding="UTF-16"?><!DOCTYPE x SYSTEM "file:///etc/passwd"><x/>'.encode("utf-16")
    assert hitit._body(utf16) is None
    assert hitit._body(one_way().encode("utf-16")) is not None  # a plain UTF-16 answer still reads
    with patch.object(hitit, "MAX_ANSWER_BYTES", 100):
        assert hitit._body(one_way().encode()) is None


# ---------- search and price check ----------

def test_pia_fares_appear_in_staff_search_as_requests_with_selling_prices():
    with patch.object(settings, "flight_markup_percent", Decimal("10")):
        view = asyncio.run(live_flights.search(ONE_WAY, ADMIN, client_factory=southair_off, hitit_factory=lambda: fake_hitit()))
    direct = next(f for f in view.journeys[0].flights if f.flight_number == "PK308")
    fare = direct.fares[0]
    assert fare.booking_mode == "request" and fare.supplier == "hitit" and fare.name == "Eco Light"
    assert fare.supplier_cost.amount_minor == 2451200 and fare.selling_price.amount_minor == 2696400  # +10%, whole rupees up
    assert {p.name: p.status for p in view.providers} == {"southair": "not_configured", "hitit": "responded"}

    assert fare.testing is True  # issue 377: labelled Testing
    staff_view = asyncio.run(live_flights.search(ONE_WAY, STAFF, client_factory=southair_off, hitit_factory=lambda: fake_hitit()))
    assert staff_view.status == "unavailable" and staff_view.journeys == []  # issue 377: plain staff never see a Testing provider
    with patch.dict(suppliers._settings, {"hitit": {"status": "live"}}):
        staff_view = asyncio.run(live_flights.search(ONE_WAY, STAFF, client_factory=southair_off, hitit_factory=lambda: fake_hitit()))
    staff_fare = staff_view.journeys[0].flights[0].fares[0]
    assert staff_fare.supplier is None and staff_fare.supplier_cost is None and staff_fare.testing is None


def test_round_trips_and_other_cabins_are_not_sent_to_hitit_yet():
    fake = fake_hitit()
    for request in (FlightSearchRequest(origin="KHI", destination="ISB", departure_date="2027-01-20", return_date="2027-01-27"),
                    FlightSearchRequest(origin="KHI", destination="ISB", departure_date="2027-01-20", cabin="business")):
        asyncio.run(live_flights.search(request, ADMIN, client_factory=southair_off, hitit_factory=lambda: fake))
    assert fake.air_shopping.await_count == 0


def test_website_searches_skip_hitit_unless_switched_on():
    website = BackOfficeUser("website", "website", NONE)
    fake = fake_hitit()
    with patch.object(settings, "hitit_base_url", "https://uat.example/x"), patch.object(settings, "hitit_username", "u"), \
         patch.object(settings, "hitit_password", SecretStr("p")), patch.object(hitit, "configured_client", lambda: fake):
        with patch.object(settings, "hitit_public_enabled", False):
            asyncio.run(live_flights.search(ONE_WAY, website, client_factory=southair_off))
            assert fake.air_shopping.await_count == 0
            asyncio.run(live_flights.search(ONE_WAY, ADMIN, client_factory=southair_off))
            assert fake.air_shopping.await_count == 1
        with patch.object(settings, "hitit_public_enabled", True):
            asyncio.run(live_flights.search(ONE_WAY, website, client_factory=southair_off))
            assert fake.air_shopping.await_count == 1  # issue 377: Hitit is Testing, the website never gets it
            with patch.dict(suppliers._settings, {"hitit": {"status": "live"}}):
                asyncio.run(live_flights.search(ONE_WAY, website, client_factory=southair_off))
            assert fake.air_shopping.await_count == 2


def test_hitit_failing_is_reported_without_hiding_others():
    failing = MagicMock()
    failing.air_shopping = AsyncMock(side_effect=hitit.HititError("timeout"))
    view = asyncio.run(live_flights.search(ONE_WAY, ADMIN, client_factory=southair_off, hitit_factory=lambda: failing))
    assert {p.name: p.status for p in view.providers}["hitit"] == "failed"


def test_price_check_finds_the_same_fare_again_and_keeps_it_a_request():
    fake = fake_hitit(one_way(), one_way(response_id="shop-2"))
    view = asyncio.run(live_flights.search(ONE_WAY, ADMIN, client_factory=southair_off, hitit_factory=lambda: fake))
    fare_id = next(f for f in view.journeys[0].flights if f.flight_number == "PK308").fares[1].id  # Smart
    quote = asyncio.run(live_flights.reprice(view.search_id, [fare_id], ADMIN, client_factory=southair_off, hitit_factory=lambda: fake))
    assert quote.booking_mode == "request" and quote.booking_enabled is False
    assert quote.selling_total.amount_minor == 2589200
    stored = live_flights.get_quote(quote.quote_id, ADMIN.user_id)
    assert stored.supplier_context == {"offer_id": "OF-SMART", "response_id": "shop-2", "pax_ids": [["ADT", "ADTPax-1"]]}


def test_price_check_for_a_family_uses_each_passenger_type():
    fake = fake_hitit(family(), family())
    view = asyncio.run(live_flights.search(FAMILY, ADMIN, client_factory=southair_off, hitit_factory=lambda: fake))
    fare_id = view.journeys[0].flights[0].fares[0].id
    quote = asyncio.run(live_flights.reprice(view.search_id, [fare_id], ADMIN, client_factory=southair_off, hitit_factory=lambda: fake))
    assert quote.selling_total.amount_minor == 5286000
    assert [(p.type, p.count, p.selling_each.amount_minor) for p in quote.passengers] == [("ADT", 2, 1825000), ("CHD", 1, 1429000), ("INF", 1, 207000)]


def test_a_changed_or_gone_fare_is_refused():
    changed = fake_hitit(one_way(), one_way(light="26000.00"))
    view = asyncio.run(live_flights.search(ONE_WAY, ADMIN, client_factory=southair_off, hitit_factory=lambda: changed))
    fare_id = next(f for f in view.journeys[0].flights if f.flight_number == "PK308").fares[0].id
    with pytest.raises(live_flights.RepriceError) as error:
        asyncio.run(live_flights.reprice(view.search_id, [fare_id], ADMIN, client_factory=southair_off, hitit_factory=lambda: changed))
    assert error.value.code == "fare_gone"

    gone = fake_hitit(one_way(), answer([]))
    view = asyncio.run(live_flights.search(ONE_WAY, ADMIN, client_factory=southair_off, hitit_factory=lambda: gone))
    fare_id = view.journeys[0].flights[0].fares[0].id
    with pytest.raises(live_flights.RepriceError) as error:
        asyncio.run(live_flights.reprice(view.search_id, [fare_id], ADMIN, client_factory=southair_off, hitit_factory=lambda: gone))
    assert error.value.code == "fare_gone"
