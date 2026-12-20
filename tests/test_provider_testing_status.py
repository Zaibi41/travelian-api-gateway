"""Issue 377: Testing / Live status of providers, and Rs-only fares for agencies and the website.

A Testing provider (Kyte, Hitit, Al Ayyan until a Super Admin switches them Live) is searched and shown to Super Admin and
Admin only, labelled Testing. Agencies and the website see fares priced in PKR only. Both rules are the gateway's."""

import asyncio
import time
from datetime import timedelta
from decimal import Decimal
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from app.core.agency_user import AgencyViewer
from app.core.config import settings
from app.core.field_visibility import ALL, NONE, BackOfficeUser, FieldVisibility
from app.schemas.group_ticketing import GroupInventory, GroupTicket
from app.schemas.live_flights import HoldRequest
from app.services import flight_holds, flight_requests, group_holds, group_ticketing, group_ticketing_view, live_flights, public_booking, suppliers
from app.services.group_ticketing import group_ticket_id
from tests.kyte.test_kyte import EUR, ONE_WAY, fake_kyte, offer, southair_off

PKR = {"code": "PKR", "decimals": 2}
GBP = {"code": "GBP", "decimals": 2}
ROLES = {
    "super_admin": BackOfficeUser("u-sa", "super_admin", ALL),
    "admin": BackOfficeUser("u-ad", "admin", ALL),
    "staff": BackOfficeUser("u-st", "staff", NONE),
    "staff_names": BackOfficeUser("u-sn", "staff", FieldVisibility(supplier_names=True, cost_and_margin=False)),
    "agency_owner": AgencyViewer("u-ao", "agency_owner", NONE, frozenset(), "ag-1"),
    "agency_staff": AgencyViewer("u-as", "agency_staff", NONE, frozenset(), "ag-1"),
    "website": BackOfficeUser("website", "website", NONE),
}
BACK_OFFICE_TESTING = ("super_admin", "admin")
NOT_TESTING = ("staff", "staff_names", "agency_owner", "agency_staff", "website")


@pytest.fixture(autouse=True)
def setup():
    live_flights._quotes.clear()
    live_flights._sessions.clear()
    suppliers._settings = {}
    suppliers.forget()
    with patch.object(settings, "flight_markup_percent", Decimal("0")), patch.object(settings, "flight_markup_fixed_minor", 0), \
         patch.object(settings, "sooperfare_base_url", None), patch.object(settings, "kyte_api_key", None), \
         patch.object(suppliers, "_load", lambda: dict(suppliers._settings)):
        yield
    suppliers._settings = {}
    suppliers.forget()


def live(*codes):
    return patch.dict(suppliers._settings, {code: {"status": "live"} for code in codes})


def shop(*prices):
    """One flight (S1) with one offer per (price, currency)."""
    from tests.kyte.test_kyte import segment

    return {"legs": {"L1": {"id": "L1", "departureAirport": "LGW", "arrivalAirport": "BCN", "flightSolutions": ["S1"]}},
            "flightSolutions": {"S1": {"id": "S1", "journeyLegId": "L1", "totalDuration": 125, "segments": [
                segment("U28001-LGW-BCN", "U2", "easyJet", "8001", "LGW", "BCN", "2026-12-04", "06:10", "09:15", 125)]}},
            "offers": {f"O{i}": offer(f"O{i}", "S1", price, f"Fare {i}", currency=currency) for i, (price, currency) in enumerate(prices, 1)}}


def search(role, fake=None, request=ONE_WAY):
    fake = fake or fake_kyte(shop=shop((6123, EUR)))
    view = asyncio.run(live_flights.search(request, ROLES[role], client_factory=southair_off, kyte_factory=lambda: fake))
    return view, fake


def fares(view):
    return [fare for journey in view.journeys for flight in journey.flights for fare in flight.fares]


# ---------- the helper ----------

@pytest.mark.parametrize("role", BACK_OFFICE_TESTING)
def test_super_admin_and_admin_may_see_testing_providers(role):
    assert all(suppliers.visible_to(code, ROLES[role]) for code in ("kyte", "hitit", "al_ayyan", "southair"))


@pytest.mark.parametrize("role", NOT_TESTING)
def test_nobody_else_sees_testing_providers(role):
    assert [suppliers.visible_to(code, ROLES[role]) for code in ("kyte", "hitit", "al_ayyan")] == [False] * 3
    assert all(suppliers.visible_to(code, ROLES[role]) for code in ("southair", "sooperfare", "skypass", "ratehawk", "hotelbeds"))


def test_the_starting_status_and_a_stored_status():
    assert [suppliers.status_of(code) for code in ("kyte", "hitit", "al_ayyan", "southair", "dhillu_sahi", "nobody")] == \
        ["testing", "testing", "testing", "live", "live", "live"]
    with live("kyte"):
        assert suppliers.status_of("kyte") == "live" and suppliers.visible_to("kyte", ROLES["agency_owner"])
    with patch.dict(suppliers._settings, {"southair": {"status": "testing"}}):
        assert not suppliers.visible_to("southair", ROLES["agency_owner"]) and suppliers.visible_to("southair", ROLES["admin"])


def test_the_testing_marker_only_for_roles_that_may_see_supplier_names():
    assert suppliers.marked_testing("kyte", ROLES["super_admin"]) and suppliers.marked_testing("kyte", ROLES["admin"])
    assert not any(suppliers.marked_testing("kyte", ROLES[role]) for role in NOT_TESTING)
    assert not suppliers.marked_testing("southair", ROLES["super_admin"])


def test_pkr_only_for_everyone_but_the_back_office():
    assert [suppliers.pkr_only(ROLES[role]) for role in ROLES] == [False, False, False, False, True, True, True]
    assert suppliers.currency_allowed("GBP", ROLES["super_admin"]) and suppliers.currency_allowed("PKR", ROLES["agency_owner"])
    assert not suppliers.currency_allowed("gbp", ROLES["agency_owner"]) and not suppliers.currency_allowed("GBP", ROLES["website"])


# ---------- flight search ----------

@pytest.mark.parametrize("role", BACK_OFFICE_TESTING)
def test_super_admin_and_admin_get_kyte_labelled_testing(role):
    view, _ = search(role)
    [fare] = fares(view)
    assert fare.testing is True and fare.supplier == "kyte"
    assert [p.testing for p in view.providers if p.name == "kyte"] == [True]
    assert '"testing":true' in view.model_dump_json(exclude_none=True).replace(" ", "")


@pytest.mark.parametrize("role", NOT_TESTING)
def test_nobody_else_is_searched_or_shown_kyte(role):
    view, fake = search(role)
    assert fares(view) == [] and fake.shop.await_count == 0  # not even searched
    assert "testing" not in view.model_dump_json(exclude_none=True)


@pytest.mark.parametrize("role", ["agency_owner", "agency_staff", "website"])
def test_a_live_provider_shows_agencies_and_the_website_pkr_fares_only(role):
    fake = fake_kyte(shop=shop((6123, PKR), (7000, GBP), (8000, EUR)))
    with live("kyte"):
        view, fake = search(role, fake)
    [fare] = fares(view)
    assert fake.shop.await_count == 1
    assert fare.selling_price.currency == "PKR" and fare.testing is None
    assert "GBP" not in view.model_dump_json() and "EUR" not in view.model_dump_json()
    # the fares that were hidden can't be priced later from this search
    session = live_flights.get_session(view.search_id, ROLES[role].user_id)
    assert [ref.ky.currency for ref in session.fares.values()] == ["PKR"]


def test_the_back_office_keeps_every_currency():
    fake = fake_kyte(shop=shop((6123, PKR), (7000, GBP)))
    with live("kyte"):
        view, _ = search("staff", fake)
    assert sorted(fare.selling_price.currency for fare in fares(view)) == ["GBP", "PKR"]
    assert all(fare.testing is None for fare in fares(view))  # Live: no label


def test_a_flight_with_only_non_pkr_fares_is_dropped():
    with live("kyte"):
        view, _ = search("agency_owner", fake_kyte(shop=shop((7000, GBP))))
    assert not any(journey.flights for journey in view.journeys)


# ---------- reprice, hold, request ----------

def test_an_old_search_cant_price_a_fare_once_the_provider_is_testing_again():
    fake = fake_kyte(shop=shop((6123, PKR)), details={"details": {"O1": {"id": "O1", "amount": 6123, "currency": PKR, "disclosures": [],
                                                                         "baggageAllowance": [], "servicingFees": []}}})
    with live("kyte"):
        view, _ = search("agency_owner", fake)
        fare_id = fares(view)[0].id
    suppliers._settings = {}  # flipped back to Testing after the search
    suppliers.forget()
    with pytest.raises(live_flights.RepriceError) as error:  # flipped back to Testing after the search
        asyncio.run(live_flights.reprice(view.search_id, [fare_id], ROLES["agency_owner"], client_factory=southair_off, kyte_factory=lambda: fake))
    assert error.value.code == "fare_gone" and fake.offer_details.await_count == 0


@pytest.mark.parametrize("role", ["agency_owner", "website"])
def test_a_non_pkr_fare_in_an_old_session_cant_be_priced(role):
    fake = fake_kyte(shop=shop((7000, GBP)))
    with live("kyte"):
        view, _ = search("staff", fake)  # the back office found it
        session = live_flights.get_session(view.search_id, ROLES["staff"].user_id)
        session.user_id = ROLES[role].user_id  # an old link opened by an agency or the website
        with pytest.raises(live_flights.RepriceError) as error:
            asyncio.run(live_flights.reprice(view.search_id, [fares(view)[0].id], ROLES[role], client_factory=southair_off, kyte_factory=lambda: fake))
    assert error.value.code == "fare_gone" and fake.offer_details.await_count == 0


def test_reprice_still_works_for_the_back_office_in_any_currency():
    fake = fake_kyte(shop=shop((6123, GBP)), details={"details": {"O1": {"id": "O1", "amount": 6123, "currency": GBP, "disclosures": [],
                                                                         "baggageAllowance": [], "servicingFees": []}}})
    view, _ = search("super_admin", fake)
    quote = asyncio.run(live_flights.reprice(view.search_id, [fares(view)[0].id], ROLES["super_admin"], client_factory=southair_off,
                                             kyte_factory=lambda: fake))
    assert quote.selling_total.currency == "GBP"


def _quote(role, currency, provider="southair"):
    quote = live_flights.Quote(id="q" * 10, user_id=ROLES[role].user_id, request=ONE_WAY, nld="", refs=[], currency=currency, supplier_total_minor=100,
                               selling_total_minor=100, passengers=[("ADT", 1, 100, 100)], expires_at=time.time() + 600, provider=provider)
    live_flights._store_quote(quote)
    return quote


def _hold_request(currency):
    from tests.kyte.test_kyte_booking import ADULT

    return HoldRequest(quote_id="q" * 10, confirmed_total={"amount_minor": 100, "currency": currency},
                       contact={"first_name": "Test", "last_name": "Customer", "email": "ops@example.invalid", "phone_code": "92", "phone": "3001234567"},
                       passengers=[ADULT])


@pytest.mark.parametrize("role", ["agency_owner", "website"])
def test_hold_and_request_refuse_a_non_pkr_quote(role):
    _quote(role, "GBP")
    with patch.object(settings, "southair_booking_enabled", True):
        with pytest.raises(flight_holds.HoldError) as held:
            asyncio.run(flight_holds.hold(_hold_request("GBP"), ROLES[role]))
        assert held.value.code == "fare_gone"
        if role != "website":
            with pytest.raises(flight_holds.HoldError) as requested:
                asyncio.run(flight_requests.create(_hold_request("GBP"), ROLES[role]))
            assert requested.value.code == "fare_gone"
        with pytest.raises(flight_holds.HoldError) as website:
            asyncio.run(flight_requests.create(_hold_request("GBP"), ROLES[role], channel="website"))
        assert website.value.code == "fare_gone"


def test_hold_and_request_refuse_a_testing_provider_quote_for_staff():
    _quote("staff", "PKR", provider="kyte")
    with patch.object(settings, "southair_booking_enabled", True):
        for call in (lambda: flight_holds.hold(_hold_request("PKR"), ROLES["staff"]), lambda: flight_requests.create(_hold_request("PKR"), ROLES["staff"])):
            with pytest.raises(flight_holds.HoldError) as error:
                asyncio.run(call())
            assert error.value.code == "fare_gone"


# ---------- group ticketing ----------

def ticket(vendor, currency, price="100000"):
    return GroupTicket(vendor=vendor, pnr="P", departure_date="2026-12-10", sector="KHI-JED", price=price, currency=currency, remaining=5,
                       supplier_group_id=f"g-{vendor}")


def inventory():
    return [GroupInventory(id=f"G-{vendor}", vendor=vendor, sector="KHI-JED", tickets=[ticket(vendor, currency)])
            for vendor, currency in (("dhillu_sahi", "PKR"), ("skypass", "GBP"), ("al_ayyan", "PKR"))]


def vendors(groups):
    return sorted(group.vendor for group in groups)


@pytest.fixture
def ayyan_open():
    with patch.object(settings, "al_ayyan_public_enabled", True):
        yield


def test_group_fares_by_role(ayyan_open):
    groups = inventory()
    assert vendors(group_ticketing.for_viewer(groups, "super_admin")) == ["al_ayyan", "dhillu_sahi", "skypass"]
    assert vendors(group_ticketing.for_viewer(groups, "admin")) == ["al_ayyan", "dhillu_sahi", "skypass"]
    assert vendors(group_ticketing.for_viewer(groups, "staff")) == ["dhillu_sahi", "skypass"]  # no Testing, but every currency
    for role in ("agency_owner", "agency_staff", "website", None):
        assert vendors(group_ticketing.for_viewer(groups, role)) == ["dhillu_sahi"]  # no Testing, no GBP
    assert vendors(group_ticketing.for_customers(groups)) == ["dhillu_sahi"]
    with live("al_ayyan"):
        assert vendors(group_ticketing.for_viewer(groups, "agency_owner")) == ["al_ayyan", "dhillu_sahi"]
        assert vendors(group_ticketing.for_viewer(groups, "staff")) == ["al_ayyan", "dhillu_sahi", "skypass"]


def test_a_group_with_mixed_currencies_keeps_only_its_pkr_tickets():
    group = GroupInventory(id="G", vendor="dhillu_sahi", sector="KHI-JED", tickets=[ticket("dhillu_sahi", "PKR"), ticket("dhillu_sahi", "GBP")])
    [shown] = group_ticketing.for_viewer([group], "agency_owner")
    assert [t.currency for t in shown.tickets] == ["PKR"]
    assert [t.currency for t in group_ticketing.for_viewer([group], "staff")[0].tickets] == ["PKR", "GBP"]
    assert len(group.tickets) == 2  # the shared inventory is not changed


def test_a_group_fare_with_no_currency_is_pkr(ayyan_open):
    group = GroupInventory(id="G", vendor="dhillu_sahi", sector="KHI-JED", tickets=[ticket("dhillu_sahi", None)])
    assert vendors(group_ticketing.for_viewer([group], "agency_owner")) == ["dhillu_sahi"]


def test_the_testing_marker_on_a_group_fare(ayyan_open):
    item = ticket("al_ayyan", "PKR")
    assert group_ticketing_view.ticket_view(item, ALL).testing is True
    assert group_ticketing_view.ticket_view(item, NONE).testing is None
    assert group_ticketing_view.ticket_view(item, FieldVisibility(supplier_names=True, cost_and_margin=False)).testing is True
    assert group_ticketing_view.ticket_view(ticket("dhillu_sahi", "PKR"), ALL).testing is None
    with live("al_ayyan"):
        assert group_ticketing_view.ticket_view(item, ALL).testing is None


@pytest.mark.parametrize("vendor, currency", [("skypass", "GBP"), ("al_ayyan", "PKR")])
def test_a_group_hold_refuses_a_hidden_fare_for_an_agency_or_the_website(ayyan_open, vendor, currency):
    from tests.group_ticketing.test_al_haider_hold import adult
    from app.schemas.group_holds import GroupHoldRequest

    item = ticket(vendor, currency)
    groups = [GroupInventory(id="G", vendor=vendor, sector="KHI-JED", tickets=[item])]

    async def fetch():
        return groups
    request = GroupHoldRequest.model_validate({
        "ticket_id": group_ticket_id(item), "adults": 1, "fare_terms_acknowledged": True,
        "contact": {"full_name": "Test Traveler", "phone": "+92 300 1234567", "email": "t@example.invalid"},
        "passengers": [adult().model_dump(mode="json")]})
    for role in ("agency_owner", "website"):
        with pytest.raises(group_holds.GroupHoldError) as error:
            asyncio.run(group_holds.hold(request, ROLES[role], fetch))
        assert error.value.code == "fare_gone"


def test_the_website_group_search_never_returns_a_hidden_fare(ayyan_open):
    async def fetch():
        return inventory()
    public_booking._cache = None
    with patch.object(public_booking, "fetch_all_group_inventory", fetch), patch.object(settings, "public_search_cache_seconds", 0):
        data = asyncio.run(public_booking.search(None, None, None, 1))["data"]
    assert [group["tickets"][0].get("supplier") for group in data] == [None] and len(data) == 1


# ---------- hotels ----------

def test_agencies_and_the_website_see_hotel_rates_in_pkr_only():
    from tests.ratehawk.test_search import BODY, fake_client
    from app.services import hotel_search

    for role in ("agency_owner", "website", "super_admin"):
        async def rate(value=None):
            return value
        with patch.object(hotel_search, "configured_client", lambda: fake_client()), patch.object(hotel_search, "exchange_rate", rate):
            view = asyncio.run(hotel_search.search(hotel_search.HotelSearchRequest.model_validate(BODY), ROLES[role]))
        currencies = {rate.total.currency for hotel in view.hotels for rate in hotel.rates}
        if role == "super_admin":
            assert currencies == {"USD"}  # the back office keeps unconverted rates
        else:
            assert currencies == set() and view.hotels == []  # unconverted USD rates are hidden
    with patch.object(hotel_search, "configured_client", lambda: fake_client()), patch.object(hotel_search, "exchange_rate", AsyncMock(return_value=Decimal("280"))):
        view = asyncio.run(hotel_search.search(hotel_search.HotelSearchRequest.model_validate(BODY), ROLES["agency_owner"]))
    assert view.hotels and {rate.total.currency for hotel in view.hotels for rate in hotel.rates} == {"PKR"}  # converted rates stay


def test_a_testing_hotel_provider_is_labelled_for_super_admin_and_admin_only():
    from tests.ratehawk.test_search import BODY, fake_client
    from app.services import hotel_search

    def run(role):
        with patch.object(hotel_search, "configured_client", lambda: fake_client()), \
             patch.object(hotel_search, "exchange_rate", AsyncMock(return_value=Decimal("280"))):
            return asyncio.run(hotel_search.search(hotel_search.HotelSearchRequest.model_validate(BODY), ROLES[role]))

    assert all(hotel.testing is None for hotel in run("super_admin").hotels)  # RateHawk is Live by default
    with patch.dict(suppliers._settings, {"ratehawk": {"status": "testing"}}):
        for role in BACK_OFFICE_TESTING:
            hotels = run(role).hotels
            assert hotels and all(hotel.testing is True for hotel in hotels)
        for role in NOT_TESTING:
            assert all(hotel.testing is None for hotel in run(role).hotels)


# ---------- website caches ----------

def test_the_website_caches_are_still_cleared_when_a_status_changes():
    public_booking.forget_flight_prices()
    public_booking.forget_group_results()
    assert callable(public_booking.forget_flight_prices) and callable(public_booking.forget_group_results)
