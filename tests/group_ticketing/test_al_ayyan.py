"""Al Ayyan group inventory. Answers as read live on 2 December 2026; fake transport only."""

import asyncio
import json
from datetime import datetime, timedelta, timezone
from unittest.mock import patch

import httpx
import pytest
from pydantic import SecretStr

from app.core.config import settings
from app.core.field_visibility import ALL, NONE
from app.services.group_ticketing import get_group_inventory_vendors, group_ticket_id
from app.services.group_ticketing_view import inventory_view
from app.schemas.live_flights import HoldContact, HoldPassenger
from app.services import group_holds, group_ticketing, public_booking, suppliers
from app.services.group_holds import SupplierRefused
from app.vendors.group_ticketing.al_ayyan import holds, inventory


def group(**changes):
    return {"BookingId": "y9WdqQbL", "Name": "03DEC-SKT-RUH-F3", "AirLineName": "Flyadeal", "AirLineCode": "F3", "DepartureDate": "2026-12-03",
            "ArrivalDate": "2026-12-03", "SalePrice": 100000.0, "DepartureAirportCode": "SKT", "ArrivalAirportCode": "RUH", "RouteCodes": "SKT-RUH",
            "Luggage": "25+07", "MealNote": "No", "AvailableSeats": 1,
            "Routes": [{"Order": 1, "FlightNo": "F3126", "DepartureAirportCode": "SKT", "ArrivalAirportCode": "RUH", "RouteCodes": "SKT-RUH",
                        "DepartureDate": "2026-12-03", "DepartureTime": "10:35", "DepartureTerminal": "N/A", "ArrivalDate": "2026-12-03",
                        "ArrivalTime": "13:10", "ArrivalTerminal": "N/A"}], **changes}


@pytest.fixture(autouse=True)
def configured():
    inventory._token = None
    with patch.multiple(settings, al_ayyan_base_url="https://al-ayyan.invalid/", al_ayyan_api_token=SecretStr("key-1"), al_ayyan_username="agent",
                        al_ayyan_password=SecretStr("pass-1")), \
            patch.object(inventory, "_now", lambda: datetime(2026, 12, 2, 12, 0, tzinfo=inventory.SUPPLIER_TIME_ZONE)):
        yield
    inventory._token = None


def fake(results=None, expire_first=False, login=None):
    calls = []

    def answer(request):
        calls.append((request.url.path, dict(request.headers), json.loads(request.content)))
        if request.url.path.endswith("/Authenticate/Login"):
            return login or httpx.Response(200, json={"AccessToken": f"tok{len(calls)}", "ExpiresIn": 7200, "RefreshToken": "r"})
        if expire_first and request.headers["authorization"] == "Bearer tok1":
            return httpx.Response(401)
        return httpx.Response(200, json=results if results is not None else {"Results": [group()]})

    return httpx.MockTransport(answer), calls


def fetch(transport):
    return asyncio.run(inventory.fetch_inventory(transport))


def test_login_then_search_with_the_api_token_header():
    transport, calls = fake()
    [found] = fetch(transport)
    assert [c[0] for c in calls] == ["/api/AgentApi/Authenticate/Login", "/api/AgentApi/SearchGroups"]
    assert calls[0][1]["x-api-token"] == calls[1][1]["x-api-token"] == "key-1" and calls[1][1]["authorization"] == "Bearer tok1"
    assert calls[0][2] == {"username": "agent", "password": "pass-1"} and calls[1][2]["flexible"] is True
    ticket = found.tickets[0]
    assert (ticket.vendor, ticket.sector, ticket.airline, ticket.price, ticket.remaining) == ("al_ayyan", "SKT - RUH", "Flyadeal", 100000.0, 1)
    assert (ticket.baggage, ticket.hand_carry, ticket.meal, ticket.departure_date) == ("25", "7", "No", "2026-12-03")
    leg = ticket.legs[0]
    assert (leg.flight_number, leg.departure_time, leg.arrival_time, leg.direction) == ("F3126", "10:35", "13:10", "outbound")
    fetch(transport)
    assert len(calls) == 3  # the login is kept


def test_an_ended_login_is_renewed_once():
    transport, calls = fake(expire_first=True)
    assert len(fetch(transport)) == 1
    assert [c[0].rsplit("/", 1)[-1] for c in calls] == ["Login", "SearchGroups", "Login", "SearchGroups"]


def refresh_fake(refresh_answer):
    calls = []

    def answer(request):
        calls.append((request.url.path.rsplit("/", 1)[-1], json.loads(request.content)))
        if request.url.path.endswith("/Authenticate/Login"):
            return httpx.Response(200, json={"AccessToken": "login-tok", "ExpiresIn": 7200, "RefreshToken": "r1"})
        if request.url.path.endswith("/RefreshToken"):
            return refresh_answer
        return httpx.Response(200, json={"Results": [group()]})

    return httpx.MockTransport(answer), calls


def test_an_ended_token_is_refreshed_instead_of_logging_in_again():
    transport, calls = refresh_fake(httpx.Response(200, json={"AccessToken": "new-tok", "ExpiresIn": 7200, "RefreshToken": "r2"}))
    fetch(transport)
    inventory._token = (inventory._token[0], 0.0, inventory._token[2])  # the kept token has ended
    fetch(transport)
    assert [c[0] for c in calls] == ["Login", "SearchGroups", "RefreshToken", "SearchGroups"]
    assert calls[2][1] == {"refreshToken": "r1"} and inventory._token[0] == "new-tok" and inventory._token[2] == "r2"


@pytest.mark.parametrize("refresh_answer", [httpx.Response(401), httpx.Response(200, json={"Message": "no"})])
def test_a_failed_refresh_logs_in_again(refresh_answer):
    transport, calls = refresh_fake(refresh_answer)
    fetch(transport)
    inventory._token = (inventory._token[0], 0.0, inventory._token[2])
    assert len(fetch(transport)) == 1
    assert [c[0] for c in calls] == ["Login", "SearchGroups", "RefreshToken", "Login", "SearchGroups"]


@pytest.mark.parametrize("now, listed", [
    (datetime(2026, 12, 3, 10, 34, tzinfo=inventory.SUPPLIER_TIME_ZONE), True),
    (datetime(2026, 12, 3, 10, 35, tzinfo=inventory.SUPPLIER_TIME_ZONE), False),  # the 10:35 flight has left
    (datetime(2026, 12, 3, 5, 36, tzinfo=timezone.utc), False),  # 10:36 in Pakistan
])
def test_a_departed_group_is_not_listed(now, listed):
    with patch.object(inventory, "_now", lambda: now):
        assert len(inventory.normalize([group()])) == (1 if listed else 0)


def test_without_a_time_a_group_is_listed_for_its_whole_day():
    row = group(Routes=[{**group()["Routes"][0], "DepartureTime": None}])
    with patch.object(inventory, "_now", lambda: datetime(2026, 12, 3, 23, 0, tzinfo=inventory.SUPPLIER_TIME_ZONE)):
        assert len(inventory.normalize([row])) == 1
    with patch.object(inventory, "_now", lambda: datetime(2026, 12, 4, 0, 1, tzinfo=inventory.SUPPLIER_TIME_ZONE)):
        assert inventory.normalize([row]) == []


@pytest.mark.parametrize("transport_args, code", [
    (dict(login=httpx.Response(401, json={"Message": "Invalid credentials"})), "upstream_http_401"),
    (dict(login=httpx.Response(200, json={})), "invalid_response"),
    (dict(results={"Results": None}), "invalid_response"),
    (dict(results={"Results": [{"Name": "no id"}]}), "invalid_response"),
])
def test_unusable_answers_fail_without_leaking_credentials(transport_args, code):
    with pytest.raises(inventory.AlAyyanError) as error:
        fetch(fake(**transport_args)[0])
    assert error.value.error_code == code and "pass-1" not in str(error.value) and "key-1" not in str(error.value)


def test_a_return_route_is_marked():
    routes = group()["Routes"] + [{"Order": 2, "FlightNo": "F3-127", "DepartureAirportCode": "RUH", "ArrivalAirportCode": "SKT",
                                  "DepartureDate": "2026-12-20", "DepartureTime": "14:00", "ArrivalDate": "2026-12-20", "ArrivalTime": "20:00"}]
    legs = inventory.normalize([group(Routes=list(reversed(routes)))])[0].tickets[0].legs
    assert [(leg.flight_number, leg.direction) for leg in legs] == [("F3126", "outbound"), ("F3127", "return")]


def test_identity_survives_a_price_or_seat_change_and_customers_never_see_the_supplier():
    ids = {group_ticket_id(inventory.normalize([row])[0].tickets[0]) for row in (group(), group(SalePrice=90000, AvailableSeats=9))}
    assert len(ids) == 1
    assert len({group_ticket_id(inventory.normalize([row])[0].tickets[0]) for row in (group(), group(BookingId="19R86xvE"))}) == 2
    found = inventory.normalize([group()])
    public = inventory_view(found, NONE).model_dump_json(exclude_none=True)
    assert "ayyan" not in public.lower() and "y9WdqQbL" not in public
    ticket = inventory_view(found, NONE).data[0].tickets[0]
    assert ticket.can_hold is True and ticket.selling_price.currency == "PKR" and ticket.supplier_cost is None
    admin = inventory_view(found, ALL).data[0].tickets[0]
    assert admin.group_source.provider_name == "Al Ayyan" and admin.group_source.supplier_group_id == "y9WdqQbL"
    assert admin.supplier_cost.amount_minor == 10_000_000 and admin.can_hold is True


def test_registered_only_when_configured():
    assert "al_ayyan" in [name for name, _ in get_group_inventory_vendors()]
    with patch.object(settings, "al_ayyan_api_token", None):
        assert "al_ayyan" not in [name for name, _ in get_group_inventory_vendors()]


# ---------- who sees it ----------

@pytest.mark.parametrize("test_system, public, hidden", [
    (True, False, True),
    (False, False, True),
    (True, True, False),   # AL_AYYAN_PUBLIC_ENABLED alone decides
    (False, True, False),
])
def test_customers_see_it_only_once_opened(test_system, public, hidden):
    with patch.object(settings, "al_ayyan_test_system", test_system), patch.object(settings, "al_ayyan_public_enabled", public), \
         patch.dict(suppliers._settings, {"al_ayyan": {"status": "live"}}):  # issue 377: Testing hides it from customers on its own
        groups = inventory.normalize([group()])
        assert (group_ticketing.for_customers(groups) == []) is hidden

        async def fetch():
            return groups
        public_booking._cache = None
        with patch.object(public_booking, "fetch_all_group_inventory", fetch), patch.object(settings, "public_search_cache_seconds", 0):
            assert (asyncio.run(public_booking.search(None, None, None, 1))["data"] == []) is hidden


def test_a_guest_cant_hold_a_staff_only_fare_even_with_its_id():
    from tests.group_ticketing.test_al_haider_hold import adult
    from app.schemas.group_holds import GroupHoldRequest

    groups = inventory.normalize([group()])

    async def fetch():
        return groups
    request = GroupHoldRequest.model_validate({
        "ticket_id": group_ticket_id(groups[0].tickets[0]), "adults": 1, "fare_terms_acknowledged": True,
        "contact": {"full_name": "Test Traveler", "phone": "+92 300 1234567", "email": "t@example.invalid"},
        "passengers": [adult().model_dump(mode="json")]})
    with patch.object(settings, "al_ayyan_public_enabled", False), pytest.raises(group_holds.GroupHoldError) as error:
        asyncio.run(group_holds.hold(request, public_booking.WEBSITE, fetch))
    assert error.value.code == "fare_gone"


# ---------- holds (BookGroup) ----------

CONTACT = HoldContact(first_name="Test", last_name="Traveler", email="t@example.invalid", phone_code="92", phone="3001234567")


def adult(**changes):
    return HoldPassenger.model_validate({"type": "ADT", "title": "MR", "first_name": "Test", "last_name": "Traveler", "date_of_birth": "1990-01-15",
                                         "id_type": "PSPT", "document_number": "AB1234567", "document_country": "PAK",
                                         "document_expiry": "2034-01-01", "document_issue_date": "2024-01-01", "nationality": "PAK", **changes})


def held_answer(**changes):
    ends = datetime.now(inventory_zone()) + timedelta(hours=1)
    return {"Message": "Booking placed on hold successfully", "SaleReferenceKey": "bd6ae0b5-ea99", "PNRNo": "PFNWJU", "BookingId": "y9WdqQbL",
            "PassengersCount": 1, "Status": "On_Hold", "ExpiryTime": f"{ends:%Y-%m-%d %H:%M:%S}", **changes}


def inventory_zone():
    return holds.SUPPLIER_TIME_ZONE


def book(answer, passengers=None):
    calls = []

    def respond(request):
        calls.append((request.url.path.rsplit("/", 1)[-1], json.loads(request.content)))
        if request.url.path.endswith("/Login"):
            return httpx.Response(200, json={"AccessToken": "tok", "ExpiresIn": 7200})
        if isinstance(answer, Exception):
            raise answer
        return answer if isinstance(answer, httpx.Response) else httpx.Response(200, json=answer)

    provider = holds.AlAyyanHoldProvider(httpx.MockTransport(respond))
    ticket = inventory.normalize([group()])[0].tickets[0]
    return calls, lambda: asyncio.run(provider.hold(ticket, passengers or [adult()], CONTACT))


def test_a_hold_keeps_the_pnr_the_reference_and_the_suppliers_own_expiry():
    calls, hold = book(held_answer())
    held = hold()
    assert (held.pnr, held.supplier_ref, held.cost_per_adult.amount_minor) == ("PFNWJU", "bd6ae0b5-ea99", 10_000_000)
    assert timedelta(minutes=58) < held.supplier_expires_at - datetime.now(timezone.utc) <= timedelta(hours=1)
    assert calls[1] == ("BookGroup", {"bookingId": "y9WdqQbL", "passengers": [
        {"ticketType": "Adult", "passengerTitle": "Mr", "passengerFirstName": "Test", "passengerLastName": "Traveler", "passengerDOB": "1990-01-15",
         "docNumber": "AB1234567", "documentIssue": "2024-01-01", "documentExpiry": "2034-01-01"}]})
    assert [name for name, _ in calls] == ["Login", "BookGroup"]


def test_an_unreadable_expiry_uses_our_own_time():
    for value in (None, "soon", "2020-01-01 00:00:00", "2099-01-01 00:00:00"):
        assert book(held_answer(ExpiryTime=value))[1]().supplier_expires_at is None


@pytest.mark.parametrize("answer, error", [
    (httpx.Response(400, json={"Message": "No seats"}), SupplierRefused), (httpx.Response(409), SupplierRefused),
    (httpx.Response(500), inventory.AlAyyanError), (httpx.ReadTimeout("slow"), inventory.AlAyyanError), (httpx.Response(401), inventory.AlAyyanError),
    ({"Message": "ok"}, inventory.AlAyyanError), (held_answer(Status="Confirmed"), inventory.AlAyyanError),
    (held_answer(SaleReferenceKey=""), inventory.AlAyyanError), (held_answer(BookingId="other"), inventory.AlAyyanError),
    (held_answer(PassengersCount=2), inventory.AlAyyanError),
])
def test_anything_but_a_confirmed_hold_fails_and_is_never_retried(answer, error):
    calls, hold = book(answer)
    with pytest.raises(error):
        hold()
    assert [name for name, _ in calls].count("BookGroup") == 1


def test_a_passport_is_needed_and_the_test_system_is_marked():
    provider = holds.AlAyyanHoldProvider()
    assert provider.check_passengers([adult()]) == []
    assert provider.check_passengers([adult(id_type="NATI", document_number="3520112345671", document_country=None, document_expiry=None)])
    for bad in (None, (datetime.now() + timedelta(days=2)).date().isoformat()):
        assert provider.check_passengers([adult(document_issue_date=bad)]) == [(0, "document_issue_date")]
    assert inventory_view(inventory.normalize([group()]), NONE).data[0].tickets[0].needs_passport_issue_date is True
    assert provider.sandbox is False
    with patch.object(settings, "al_ayyan_test_system", True):
        assert provider.sandbox is True
