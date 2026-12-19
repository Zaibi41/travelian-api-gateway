"""Partner (machine client) tokens: which routes they reach, what a request may say, the limit and the response lists."""

from unittest.mock import AsyncMock

import pytest
from fastapi.routing import APIRoute
from fastapi.testclient import TestClient

from app.core import integration_security, partner_limit
from app.core.agency_user import PartnerViewer
from app.core.authentication import require_authenticated_user
from app.core.config import settings
from app.core.field_visibility import NONE
from app.core.integration_security import require_machine
from app.db import agency_access
from app.main import app
from app.schemas import partner as schemas
from app.services import hotel_search, live_flights

from tests.partner import tokens

PARTNER_PATHS = {
    "/v1/auth/integration",
    "/v1/integrations/group-ticketing/inventory",
    "/v1/integrations/group-ticketing/search",
    "/v1/integrations/flights/search",
    "/v1/integrations/hotels/destinations",
    "/v1/integrations/hotels/search",
    "/v1/integrations/hotels/rates",
}
#: Shared with staff; a machine token is checked there and then always refused (no machine booking).
MACHINE_REFUSED = {"/v1/group-ticketing/bookings", "/v1/group-ticketing/booking-details"}
FLIGHT_BODY = {"origin": "KHI", "destination": "LHE", "departure_date": "2030-01-10"}
HOTEL_BODY = {"destination": "Dubai", "check_in": "2030-01-10", "check_out": "2030-01-12", "rooms": [{"adults": 2}]}


def _calls(dependant):
    for sub in dependant.dependencies:
        yield sub.call
        yield from _calls(sub)


def _routes():
    try:  # newer FastAPI keeps included routers nested
        from fastapi.routing import iter_route_contexts
    except ImportError:
        return [(route.path, route) for route in app.routes if isinstance(route, APIRoute)]
    return [(route.path, route) for route in iter_route_contexts(app.routes) if isinstance(route.original_route, APIRoute)]


ROUTES = _routes()
HUMAN_ROUTES = [(path, method) for path, route in ROUTES if require_authenticated_user in set(_calls(route.dependant))
                for method in route.methods]


@pytest.fixture(autouse=True)
def configured(monkeypatch):
    tokens.configure(monkeypatch)
    partner_limit.limiter._hits.clear()
    monkeypatch.setattr(integration_security, "lookup",
                        lambda issuer, client_id: {"agency_id": "ag-1", "scopes": [tokens.FLIGHTS, tokens.HOTELS, tokens.GROUPS]})
    monkeypatch.setattr(agency_access, "allowed_for_agency", lambda agency_id: frozenset({"southair", "ratehawk"}))


@pytest.fixture
def client():
    return TestClient(app, raise_server_exceptions=False)


def _url(path: str) -> str:
    import re

    return re.sub(r"\{[^}]+\}", "11111111-1111-4111-8111-111111111111", path)


def test_the_app_has_the_routes_this_file_checks():
    assert len(HUMAN_ROUTES) > 100
    assert PARTNER_PATHS <= {path for path, _ in ROUTES}


def test_only_the_partner_routes_accept_a_machine_token():
    assert {path for path, route in ROUTES if require_machine in set(_calls(route.dependant))} == PARTNER_PATHS


def test_no_human_or_admin_route_accepts_a_machine_token(client):
    headers = tokens.machine()
    accepted = [(method, path) for path, method in HUMAN_ROUTES
                if client.request(method, _url(path), headers=headers).status_code != 401]
    assert accepted == []


def test_every_admin_and_booking_route_needs_a_human(client):
    """Anything under admin, agency or a booking path that doesn't depend on a sign-in at all must still refuse."""
    headers = tokens.machine()
    human_paths = {path for path, _ in HUMAN_ROUTES}
    for path, route in ROUTES:
        if path in human_paths or path in PARTNER_PATHS or path.startswith("/v1/public/"):
            continue
        if not any(word in path for word in ("/admin", "/agency", "/booking", "/hold", "/finance")):
            continue
        for method in route.methods:
            status = client.request(method, _url(path), headers=headers).status_code
            assert status in (401, 403, 503), (method, path, status)
            assert path in MACHINE_REFUSED, (method, path)


def test_a_human_token_does_not_open_partner_routes(client):
    for path in PARTNER_PATHS:
        method = "GET" if path.endswith(("inventory", "/auth/integration")) else "POST"
        assert client.request(method, path, headers=tokens.human("someone"), json={}).status_code == 401, path
        assert client.request(method, path, json={}).status_code == 401, path


@pytest.mark.parametrize("path,body,scope", [
    ("/v1/integrations/flights/search", FLIGHT_BODY, tokens.FLIGHTS),
    ("/v1/integrations/hotels/search", HOTEL_BODY, tokens.HOTELS),
    ("/v1/integrations/hotels/destinations", {"query": "Dubai"}, tokens.HOTELS),
    ("/v1/integrations/hotels/rates", {"search_id": "x" * 12, "hotel_id": "y" * 12}, tokens.HOTELS),
])
def test_each_product_needs_its_own_scope(client, monkeypatch, path, body, scope):
    called = AsyncMock()
    monkeypatch.setattr(live_flights, "search", called)
    monkeypatch.setattr(hotel_search, "search", called)
    monkeypatch.setattr(hotel_search, "suggest", called)
    others = [s for s in (tokens.FLIGHTS, tokens.HOTELS, tokens.GROUPS) if s != scope]
    assert client.post(path, json=body, headers=tokens.machine(tokens.PARTNER, *others)).status_code == 403  # not in the token
    with monkeypatch.context() as patched:  # in the token, but the client isn't registered for it
        patched.setattr(integration_security, "lookup", lambda *a: {"agency_id": "ag-1", "scopes": others})
        assert client.post(path, json=body, headers=tokens.machine()).status_code == 403
    for setting in ("integration_flight_search_scope", "integration_hotel_search_scope"):
        monkeypatch.setattr(settings, setting, None)
    assert client.post(path, json=body, headers=tokens.machine()).status_code == 503  # off by default
    called.assert_not_called()


def test_the_scope_settings_are_off_by_default():
    fields = type(settings).model_fields
    assert fields["integration_flight_search_scope"].default is None and fields["integration_hotel_search_scope"].default is None
    assert fields["integration_rate_limit_per_minute"].default == 20


@pytest.mark.parametrize("path,body", [("/v1/integrations/flights/search", FLIGHT_BODY), ("/v1/integrations/hotels/search", HOTEL_BODY),
                                       ("/v1/integrations/hotels/destinations", {"query": "Dubai"})])
@pytest.mark.parametrize("extra", [{"agency_id": "other-agency"}, {"providers": ["kyte"]}, {"role": "super_admin"}])
def test_the_body_cannot_name_an_agency_provider_or_role(client, monkeypatch, path, body, extra):
    called = AsyncMock()
    monkeypatch.setattr(live_flights, "search", called)
    monkeypatch.setattr(hotel_search, "search", called)
    monkeypatch.setattr(hotel_search, "suggest", called)
    assert client.post(path, json={**body, **extra}, headers=tokens.machine()).status_code == 422
    called.assert_not_called()


def test_flights_are_searched_in_rupees_only(client, monkeypatch):
    called = AsyncMock()
    monkeypatch.setattr(live_flights, "search", called)
    response = client.post("/v1/integrations/flights/search", json={**FLIGHT_BODY, "currency": "USD"}, headers=tokens.machine())
    assert response.status_code == 422
    called.assert_not_called()


def test_headers_and_query_cannot_choose_the_agency(client, monkeypatch):
    seen = []

    async def search(request, viewer):
        seen.append(viewer)
        return live_flights.FlightSearchView(search_id="s", expires_at="2030-01-01T00:00:00Z", status="complete", journeys=[])

    monkeypatch.setattr(live_flights, "search", search)
    response = client.post("/v1/integrations/flights/search?agency_id=other", json=FLIGHT_BODY,
                           headers={**tokens.machine(), "X-Agency-ID": "other"})
    assert response.status_code == 200
    [viewer] = seen
    assert isinstance(viewer, PartnerViewer)
    assert (viewer.agency_id, viewer.role, viewer.visibility, viewer.actions) == ("ag-1", "agency_owner", NONE, frozenset())
    assert viewer.user_id == "partner:" + tokens.PARTNER and viewer.providers == {"southair", "ratehawk"}


def test_the_limit_is_per_client_and_only_verified_calls_count(client, monkeypatch):
    monkeypatch.setattr(settings, "integration_rate_limit_per_minute", 2)
    monkeypatch.setattr(hotel_search, "suggest", AsyncMock(return_value=hotel_search.DestinationSuggestView(destinations=[])))
    path, body = "/v1/integrations/hotels/destinations", {"query": "Dubai"}
    forged = {"Authorization": tokens.machine()["Authorization"][:-4] + "AAAA"}
    for _ in range(5):  # a forged token or a missing scope uses up nothing
        assert client.post(path, json=body, headers=forged).status_code == 401
        assert client.post(path, json=body, headers=tokens.machine(tokens.PARTNER, tokens.FLIGHTS)).status_code == 403
    assert [client.post(path, json=body, headers=tokens.machine()).status_code for _ in range(3)] == [200, 200, 429]
    limited = client.post(path, json=body, headers=tokens.machine())
    assert limited.headers["retry-after"] == "60"
    # all products together, group ticketing included
    assert client.get("/v1/integrations/group-ticketing/inventory", headers=tokens.machine()).status_code == 429
    assert client.post(path, json=body, headers=tokens.machine("secondpartner")).status_code == 200


def _fields(model):
    return set(model.model_fields)


def test_partner_responses_list_every_field_they_send():
    """Changing what partners see is deliberate: these lists must be edited with the schema."""
    money = {"selling_price", "total_price", "passenger_prices", "base_total", "taxes_total", "original_total", "saving"}
    assert _fields(schemas.PartnerFare) == {"name", "meal", "baggage", "baggage_detail", "refund", "refundable"} | money
    assert _fields(schemas.PartnerItineraryFare) == {"name", "legs", "refundable"} | money
    assert _fields(schemas.PartnerLegFare) == {"name", "baggage", "baggage_detail", "refund", "refundable", "selling_price", "total_price"}
    assert _fields(schemas.PartnerFlight) == {"airline_code", "airline_name", "flight_number", "departure_local", "arrival_local",
                                              "duration_minutes", "stops", "stop_cities", "segments", "fares"}
    assert _fields(schemas.SegmentView) == {"flight_number", "airline_code", "airline_name", "operating_code", "operating_name", "origin",
                                            "destination", "departure_local", "arrival_local", "duration_minutes", "layover_minutes"}
    assert _fields(schemas.FlightMoney) == _fields(schemas.HotelMoney) == {"amount_minor", "currency"}
    assert _fields(schemas.PassengerPrice) == {"type", "count", "selling_each"}
    assert _fields(schemas.PartnerFlightSearchView) == {"expires_at", "status", "notice", "journeys", "itineraries"}
    assert _fields(schemas.PartnerHotelSearchView) == {"search_id", "expires_at", "status", "notice", "destination", "hotels"}
    assert _fields(schemas.PartnerHotel) == {"id", "name", "star_rating", "city", "country_code", "address", "rates"}
    assert _fields(schemas.PartnerRate) == {"id", "room_type", "board", "nights", "total", "per_night", "cancellation",
                                            "free_cancellation_until"}
    assert _fields(schemas.PartnerDestination) == {"kind", "id", "name", "region_type", "country_code"}


def test_partner_searches_of_hotels_cannot_push_out_other_searches():
    hotel_search._sessions.clear()
    for index, user in enumerate(["staff"] + ["partner:a"] * 50):
        hotel_search._store(hotel_search.HotelSearchSession(id=f"s{index}", user_id=user, request=None, expires_at=hotel_search._now() + 60),
                            hotel_search.PARTNER_SESSIONS if user.startswith("partner:") else None)
    users = [session.user_id for session in hotel_search._sessions.values()]
    assert users.count("staff") == 1 and users.count("partner:a") == hotel_search.PARTNER_SESSIONS
    assert "s50" in hotel_search._sessions
    hotel_search._sessions.clear()


def test_partner_group_fares_leave_out_stock_counts_and_the_supplier_hint(client, monkeypatch):
    from app.api.routes import integration_group_ticketing as route
    from app.services.group_ticketing_view import GroupInventoryView

    hidden = {"stock": "owned", "sold": 4, "remaining": 6, "needs_passport_issue_date": True}
    view = GroupInventoryView(data=[{"id": "g", "sector": "LHE-RUH", "tickets": [{"id": "t", "flight_number": "X1", **hidden}]}])

    async def found(*args):
        return view

    monkeypatch.setattr(route, "inventory_for", found)
    monkeypatch.setattr(route, "search_for", found)
    for response in (client.get("/v1/integrations/group-ticketing/inventory", headers=tokens.machine()),
                     client.post("/v1/integrations/group-ticketing/search", headers=tokens.machine(),
                                 json={"origin": "LHE", "departure_date": "2030-01-10"})):
        assert response.status_code == 200, response.text
        ticket = response.json()["data"][0]["tickets"][0]
        assert ticket["flight_number"] == "X1"
        assert not set(hidden) & set(ticket)
