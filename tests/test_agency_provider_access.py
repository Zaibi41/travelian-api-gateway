"""Issue 378: an agency (agency owner and staff) searches and books only the providers turned on for it, on every path.
A Testing provider stays hidden whatever the agency's list says; the back office and the website are not limited."""

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest

from app.core.agency_user import AgencyViewer
from app.core.config import settings
from app.core.field_visibility import NONE
from app.schemas.group_holds import GroupHoldRequest
from app.services import (flight_holds, flight_requests, group_holds, group_ticketing, hotel_bookings, hotel_search, live_flights,
                          public_booking, quotations, suppliers)
from app.services.group_ticketing import group_ticket_id
from tests.test_provider_testing_status import (  # noqa: F401 - `setup` resets sessions, quotes and supplier settings
    PKR, ROLES, _hold_request, _quote, fake_kyte, fares, inventory, live, search, setup, shop, ticket, vendors)
from tests.kyte.test_kyte import southair_off

pytestmark = pytest.mark.agency_access

AGENCY_ROLES = ("agency_owner", "agency_staff")
UNLIMITED = ("super_admin", "admin", "staff", "staff_names", "website")
CODES = tuple(s.code for s in suppliers.SUPPLIERS if s.product != "payments")


def agency(role, *providers):
    """The role's viewer (same user id, so sessions and quotes are shared) with these providers turned on."""
    return AgencyViewer(ROLES[role].user_id, role, NONE, frozenset(), "ag-1", providers=frozenset(providers))


@pytest.mark.parametrize("role", AGENCY_ROLES)
def test_an_agency_gets_only_its_providers_and_never_a_testing_one(role):
    assert not any(suppliers.visible_to(code, agency(role)) for code in CODES)
    assert [code for code in CODES if suppliers.visible_to(code, agency(role, "southair", "skypass", "kyte"))] == ["southair", "skypass"]
    assert not suppliers.visible_to("southair", role)  # a bare role name carries no list
    assert suppliers.visible_to(suppliers.OWNED_STOCK, agency(role))


@pytest.mark.parametrize("role", UNLIMITED)
def test_nobody_else_is_limited(role):
    assert all(suppliers.visible_to(code, ROLES[role]) for code in ("southair", "sooperfare", "skypass", "al_haider", "ratehawk"))


@pytest.mark.parametrize("role", AGENCY_ROLES)
def test_flight_search_calls_only_the_agencys_providers(role):
    fake = fake_kyte(shop=shop((6123, PKR)))
    with live("kyte"), patch.dict(ROLES, {role: agency(role, "southair")}):
        view, fake = search(role, fake)
    assert fares(view) == [] and fake.shop.await_count == 0
    with live("kyte"), patch.dict(ROLES, {role: agency(role, "kyte")}):
        view, fake = search(role, fake_kyte(shop=shop((6123, PKR))))
    assert len(fares(view)) == 1 and fake.shop.await_count == 1


def test_a_testing_provider_stays_hidden_even_when_the_list_has_it():
    with patch.dict(ROLES, {"agency_owner": agency("agency_owner", "kyte")}):
        view, fake = search("agency_owner", fake_kyte(shop=shop((6123, PKR))))
    assert fares(view) == [] and fake.shop.await_count == 0


def test_an_old_search_cant_price_a_fare_of_a_provider_turned_off():
    fake = fake_kyte(shop=shop((6123, PKR)))
    with live("kyte"):
        with patch.dict(ROLES, {"agency_owner": agency("agency_owner", "kyte")}):
            view, fake = search("agency_owner", fake)
        with pytest.raises(live_flights.RepriceError) as error:
            asyncio.run(live_flights.reprice(view.search_id, [fares(view)[0].id], agency("agency_owner"), client_factory=southair_off,
                                             kyte_factory=lambda: fake))
    assert error.value.code == "fare_gone" and fake.offer_details.await_count == 0


@pytest.mark.parametrize("role", AGENCY_ROLES)
def test_an_old_quote_cant_be_held_or_requested(role):
    _quote(role, "PKR")  # a southair quote made while it was on
    with patch.object(settings, "southair_booking_enabled", True):
        for call in (flight_holds.hold, flight_requests.create):
            with pytest.raises(flight_holds.HoldError) as error:
                asyncio.run(call(_hold_request("PKR"), agency(role, "skypass")))
            assert error.value.code == "fare_gone"


@pytest.mark.parametrize("role", AGENCY_ROLES)
def test_group_fares_follow_the_agencys_list(role):
    assert group_ticketing.for_viewer(inventory(), agency(role)) == []
    assert vendors(group_ticketing.for_viewer(inventory(), agency(role, "dhillu_sahi", "al_ayyan", "skypass"))) == ["dhillu_sahi"]  # al_ayyan Testing, skypass GBP
    assert group_ticketing.ticket_hidden_for(ticket("dhillu_sahi", "PKR"), agency(role, "al_haider"))


def test_group_search_calls_only_the_agencys_suppliers():
    calls = {name: AsyncMock(return_value=[group]) for name, group in zip(("dhillu_sahi", "skypass"), inventory())}
    with patch.object(group_ticketing, "get_group_inventory_vendors", lambda: list(calls.items())):
        assert asyncio.run(group_ticketing.fetch_all_group_inventory(agency("agency_owner"))) == []
        assert [calls[name].await_count for name in calls] == [0, 0]
        groups = asyncio.run(group_ticketing.fetch_all_group_inventory(agency("agency_owner", "dhillu_sahi")))
        assert vendors(groups) == ["dhillu_sahi"] and [calls[name].await_count for name in calls] == [1, 0]
        asyncio.run(group_ticketing.fetch_all_group_inventory(ROLES["staff"]))
        assert [calls[name].await_count for name in calls] == [2, 1]


@pytest.mark.parametrize("role", AGENCY_ROLES)
def test_a_group_hold_or_quotation_refuses_a_fare_of_a_provider_turned_off(role):
    from tests.group_ticketing.test_al_haider_hold import adult

    item = ticket("dhillu_sahi", "PKR")

    async def fetch(*args):
        return inventory()
    request = GroupHoldRequest.model_validate({
        "ticket_id": group_ticket_id(item), "adults": 1, "fare_terms_acknowledged": True,
        "contact": {"full_name": "Test Traveler", "phone": "+92 300 1234567", "email": "t@example.invalid"},
        "passengers": [adult().model_dump(mode="json")]})
    with pytest.raises(group_holds.GroupHoldError) as held:
        asyncio.run(group_holds.hold(request, agency(role), fetch))
    assert held.value.code == "fare_gone"
    from app.services.group_ticketing_view import Party

    with patch.object(group_ticketing, "fetch_all_group_inventory", fetch), pytest.raises(quotations.QuotationError) as quoted:
        asyncio.run(quotations._group_ticket(group_ticket_id(item), agency(role), Party(adults=1)))
    assert quoted.value.code == "fare_gone"


@pytest.mark.parametrize("role", AGENCY_ROLES)
def test_hotels_search_price_check_and_booking_follow_the_list(role):
    from tests.ratehawk.test_search import BODY, fake_client

    request = hotel_search.HotelSearchRequest.model_validate(BODY)

    def run(viewer, client):
        with patch.object(hotel_search, "configured_client", lambda: client), \
             patch.object(hotel_search, "exchange_rate", AsyncMock(return_value=280)):
            return asyncio.run(hotel_search.search(request, viewer))

    assert run(agency(role), fake_client()).hotels == []
    view = run(agency(role, "ratehawk"), fake_client())
    assert view.hotels
    with pytest.raises(hotel_bookings.HotelBookingError) as error:  # turned off after the search
        asyncio.run(hotel_bookings.price_check(hotel_bookings.HotelPriceCheckRequest(
            search_id=view.search_id, rate_id=view.hotels[0].rates[0].id), agency(role)))
    assert error.value.code == "rate_not_found"
    with patch.object(hotel_bookings, "get_quote", lambda *a: type("Q", (), {"supplier": "ratehawk"})()), \
         pytest.raises(hotel_bookings.HotelBookingError) as booked:
        hotel_bookings._checked(SimpleNamespace(quote_id="q"), agency(role))
    assert booked.value.code == "quote_expired"


def test_agencies_with_different_providers_never_share_calendar_fares():
    one, other = agency("agency_owner", "southair"), agency("agency_owner", "sooperfare")
    assert public_booking.calendar_scope(one) != public_booking.calendar_scope(other)
    assert public_booking.calendar_scope(one) == public_booking.calendar_scope(agency("agency_staff", "southair"))
    assert len(public_booking.calendar_scope(ROLES["staff"])) == 2  # unchanged for the back office


def test_an_agency_integration_is_limited_to_its_agencys_suppliers():
    from app.api.routes import integration_group_ticketing as routes
    from app.core.authentication import AuthenticatedMachine

    machine = AuthenticatedMachine(issuer="https://test.invalid", client_id="testclient", scopes=("s/search",))
    with patch.object(routes, "authorize_machine", AsyncMock(return_value="ag-9")), \
         patch.object(routes.agency_access, "allowed_for_agency", lambda agency_id: frozenset({"skypass"}) if agency_id == "ag-9" else frozenset()):
        viewer = asyncio.run(routes.require_search(machine))
    assert viewer.agency_id == "ag-9" and suppliers.visible_to("skypass", viewer) and not suppliers.visible_to("dhillu_sahi", viewer)


def test_reprice_hold_and_search_still_work_for_an_agency_that_has_the_provider():
    fake = fake_kyte(shop=shop((6123, PKR)), details={"details": {"O1": {"id": "O1", "amount": 6123, "currency": PKR, "disclosures": [],
                                                                         "baggageAllowance": [], "servicingFees": []}}})
    with live("kyte"), patch.dict(ROLES, {"agency_owner": agency("agency_owner", "kyte")}):
        view, fake = search("agency_owner", fake)
        quote = asyncio.run(live_flights.reprice(view.search_id, [fares(view)[0].id], ROLES["agency_owner"], client_factory=southair_off,
                                                 kyte_factory=lambda: fake))
    assert quote.selling_total.currency == "PKR"


@pytest.mark.parametrize("role", AGENCY_ROLES)
def test_a_flight_quotation_cant_be_revalidated_without_a_flight_provider(role):
    from datetime import date, timedelta

    quotation = SimpleNamespace(search_request={"origin": "LHE", "destination": "DXB", "departure_date": str(date.today() + timedelta(days=30)),
                                                "adults": 1})
    with patch.object(quotations, "is_group", lambda q: False), patch.object(live_flights, "search", AsyncMock()) as called, \
         pytest.raises(quotations.QuotationError) as error:
        asyncio.run(quotations.revalidate(quotation, agency(role, "skypass")))
    assert error.value.code == "fare_gone" and called.await_count == 0
