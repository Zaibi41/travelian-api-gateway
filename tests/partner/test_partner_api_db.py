"""Partner search end to end against a disposable database: the real registry, agency access list, supplier settings and
audit log, the real search services with fake suppliers, and real signed tokens."""

import json
from contextlib import contextmanager
from datetime import date, timedelta
from decimal import Decimal
from unittest.mock import AsyncMock, MagicMock

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import text

from app.core import partner_limit
from app.core.agency_user import AgencyViewer
from app.core.config import settings
from app.core.field_visibility import ALL, NONE, BackOfficeUser
from app.db import agency_integrations as store
from app.main import app
from app.schemas.flights import FlightSearchRequest
from app.services import group_ticketing, hotel_search, live_flights, suppliers
from app.vendors.hotels.hotelbeds.client import HotelbedsNotConfigured

from tests.database.conftest import database, migrated_schema  # noqa: F401 - fixtures
from tests.partner import tokens
from tests.ratehawk import fixtures as ratehawk
from tests.sooperfare.test_agency_visibility import sooperfare_fake
from tests.southair.fixtures import HASH_EB, NLD, search_data

pytestmark = pytest.mark.agency_access

AGENCY, OTHER = "ag-partner", "ag-other"
TRAVEL = (date.today() + timedelta(days=40)).isoformat()
FLIGHT_BODY = {"origin": "KHI", "destination": "LHE", "departure_date": TRAVEL}
HOTEL_BODY = {"destination": "Dubai", "check_in": TRAVEL, "check_out": (date.today() + timedelta(days=42)).isoformat(),
              "rooms": [{"adults": 2}]}
FLIGHTS_URL, HOTELS_URL = "/v1/integrations/flights/search", "/v1/integrations/hotels/search"
SUPPLIER_WORDS = ("southair", "sooperfare", "kyte", "hitit", "ratehawk", "hotelbeds", "dhillu", "skypass", "haider", "ayyan",
                  "worldota", NLD.lower(), HASH_EB.lower())
RESTRICTED_KEYS = {"supplier", "supplier_cost", "supplier_total", "margin", "providers", "testing", "source", "images",
                   "booking_mode", "time_limit", "bookable", "agency_id", "pnr", "group_source", "subparts"}


def assert_clean(response):
    assert response.status_code == 200, response.text
    lowered = response.text.lower()
    assert [word for word in SUPPLIER_WORDS if word in lowered] == []

    def keys(node):
        if isinstance(node, dict):
            for key, value in node.items():
                yield key
                yield from keys(value)
        elif isinstance(node, list):
            for item in node:
                yield from keys(item)

    assert RESTRICTED_KEYS & set(keys(response.json())) == set()


@pytest.fixture
def world(database, monkeypatch):  # noqa: F811
    connection, metadata, _ = database
    from app.db import agencies

    monkeypatch.setattr(store, "application_engine", agencies.application_engine)
    tokens.configure(monkeypatch)
    partner_limit.limiter._hits.clear()
    monkeypatch.setattr(settings, "flight_markup_percent", Decimal("5"))
    monkeypatch.setattr(settings, "flight_markup_fixed_minor", 0)
    monkeypatch.setattr(settings, "hotel_markup_percent", Decimal("10"))

    for agency_id in (AGENCY, OTHER):
        connection.execute(metadata.tables["agencies"].insert().values(id=agency_id, name=agency_id, status="active"))
        connection.execute(metadata.tables["agency_applications"].insert().values(agency_id=agency_id, status="approved"))
    admin_id = "22222222-2222-4222-8222-222222222222"
    role_id = connection.scalar(text("SELECT id FROM roles WHERE name = 'super_admin'"))
    connection.execute(metadata.tables["users"].insert().values(id=admin_id, cognito_issuer=tokens.ISSUER, cognito_sub="admin-sub",
                                                                role_id=role_id))

    def allow(*codes, agency=AGENCY):
        connection.execute(text("DELETE FROM agency_provider_access WHERE agency_id = :a"), {"a": agency})
        for code in codes:
            connection.execute(text("INSERT INTO agency_provider_access (agency_id, provider_code) VALUES (:a, :c)"),
                               {"a": agency, "c": code})

    def status(code, value):
        connection.execute(text("INSERT INTO supplier_settings (code, status) VALUES (:c, :s)"
                                " ON CONFLICT (code) DO UPDATE SET status = :s"), {"c": code, "s": value})
        suppliers.forget()

    southair = MagicMock()
    southair.search = AsyncMock(return_value=search_data())
    southair.profile = AsyncMock(return_value={"office": {"currency": "PKR"}})
    sooperfare = sooperfare_fake("ONEAPI")
    hotels = MagicMock()
    hotels.suggest = AsyncMock(return_value=ratehawk.suggest())
    hotels.search_region = AsyncMock(return_value=ratehawk.serp())
    hotels.content_by_ids = AsyncMock(return_value=ratehawk.content())
    kyte = MagicMock()
    kyte.shop = AsyncMock(return_value={})
    hotelbeds = MagicMock(side_effect=HotelbedsNotConfigured())
    monkeypatch.setattr(live_flights, "configured_client", lambda: southair)
    monkeypatch.setattr(live_flights.sooperfare, "configured", lambda: True)
    monkeypatch.setattr(live_flights.sooperfare, "SooperfareClient", lambda: sooperfare)
    monkeypatch.setattr(live_flights.kyte, "configured", lambda: True)
    monkeypatch.setattr(live_flights.kyte, "configured_client", lambda: kyte)
    monkeypatch.setattr(live_flights.hitit, "configured", lambda: False)
    monkeypatch.setattr(hotel_search, "configured_client", lambda: hotels)
    monkeypatch.setattr(hotel_search, "hotelbeds_client", hotelbeds)
    monkeypatch.setattr(hotel_search, "exchange_rate", AsyncMock(return_value=Decimal("280")))
    live_flights._sessions.clear()
    live_flights._airlines.clear()
    live_flights._account_currency = None
    hotel_search._sessions.clear()
    hotel_search._content.clear()
    suppliers._settings = {}
    suppliers.forget()

    client = TestClient(app)
    admin = tokens.human("admin-sub")

    def register(client_id=tokens.PARTNER, scopes=(tokens.FLIGHTS, tokens.HOTELS, tokens.GROUPS), agency=AGENCY):
        return client.post("/v1/admin/agency-integrations", headers=admin,
                           json={"client_id": client_id, "agency_id": agency, "scopes": list(scopes)})

    assert register().status_code == 201
    allow("southair", "sooperfare", "ratehawk")

    class World:
        pass

    w = World()
    w.client, w.connection, w.admin, w.register, w.allow, w.status = client, connection, admin, register, allow, status
    w.southair, w.sooperfare, w.hotels, w.kyte = southair, sooperfare, hotels, kyte
    yield w
    suppliers._settings = {}
    suppliers.forget()


def post(world, url, body, headers=None):
    return world.client.post(url, json=body, headers=headers or tokens.machine())


def prices(body):
    return sorted(fare["selling_price"]["amount_minor"] for journey in body["journeys"]
                  for flight in journey["flights"] for fare in flight["fares"])


def test_flight_search_sends_the_agency_view_and_nothing_restricted(world):
    response = post(world, FLIGHTS_URL, FLIGHT_BODY)
    assert_clean(response)
    body = response.json()
    assert body["status"] == "complete" and prices(body)
    assert set(body) <= {"expires_at", "status", "notice", "journeys", "itineraries"}
    assert not any("id" in fare for journey in body["journeys"] for flight in journey["flights"] for fare in flight["fares"])
    assert live_flights._sessions == {}  # nothing kept: a partner can't go on to price or book
    # The same fares and prices as the agency's own portal search; a Super Admin search does carry supplier fields.
    import asyncio

    agency = AgencyViewer("u", "agency_owner", NONE, agency_id=AGENCY, providers=frozenset({"southair", "sooperfare"}))
    portal = asyncio.run(live_flights.search(FlightSearchRequest(**FLIGHT_BODY), agency)).model_dump(mode="json")
    assert prices(portal) == prices(body)
    assert len(live_flights._sessions) == 1  # portal searches are kept as before
    staff = asyncio.run(live_flights.search(FlightSearchRequest(**FLIGHT_BODY), BackOfficeUser("s", "super_admin", ALL)))
    assert "southair" in staff.model_dump_json().lower() and '"supplier_cost":{' in staff.model_dump_json()


def test_return_flight_search_is_clean_too(world):
    body = {**FLIGHT_BODY, "return_date": (date.today() + timedelta(days=47)).isoformat()}
    world.southair.search.return_value = search_data(round_trip=True)
    assert_clean(post(world, FLIGHTS_URL, body))


def test_only_the_agencys_providers_are_searched(world):
    world.allow("sooperfare")
    assert_clean(post(world, FLIGHTS_URL, FLIGHT_BODY))
    assert world.southair.search.await_count == 0 and world.sooperfare.search.await_count == 1
    world.allow()
    body = post(world, FLIGHTS_URL, FLIGHT_BODY).json()
    assert body["journeys"] == [] and body["status"] == "unavailable"
    assert world.sooperfare.search.await_count == 1
    assert post(world, HOTELS_URL, HOTEL_BODY).json()["hotels"] == []
    assert post(world, "/v1/integrations/hotels/destinations", {"query": "Dubai"}).json() == {"destinations": []}
    assert world.hotels.search_region.await_count == world.hotels.suggest.await_count == 0
    world.allow("southair", "ratehawk", agency=OTHER)  # another agency's access gives nothing
    assert post(world, FLIGHTS_URL, FLIGHT_BODY).json()["journeys"] == []
    assert world.southair.search.await_count == 0


def test_testing_providers_give_nothing(world):
    world.allow("southair", "sooperfare", "kyte", "hitit", "ratehawk")
    post(world, FLIGHTS_URL, FLIGHT_BODY)
    assert world.kyte.shop.await_count == 0  # Testing by default, even with access
    world.status("southair", "testing")
    world.status("sooperfare", "testing")
    world.status("ratehawk", "testing")
    calls = world.southair.search.await_count, world.sooperfare.search.await_count
    body = post(world, FLIGHTS_URL, FLIGHT_BODY).json()
    assert body["journeys"] == []
    assert (world.southair.search.await_count, world.sooperfare.search.await_count) == calls
    assert post(world, HOTELS_URL, HOTEL_BODY).json()["hotels"] == []
    assert post(world, "/v1/integrations/hotels/destinations", {"query": "Dubai"}).json() == {"destinations": []}
    assert world.hotels.search_region.await_count == world.hotels.suggest.await_count == 0


def test_hotel_destinations_search_and_rates(world):
    destinations = post(world, "/v1/integrations/hotels/destinations", {"query": "Dubai"})
    assert_clean(destinations)
    assert destinations.json()["destinations"][0]["name"] == "Dubai"
    response = post(world, HOTELS_URL, HOTEL_BODY)
    assert_clean(response)
    body = response.json()
    assert [hotel["name"] for hotel in body["hotels"]] == ["Hotel B", "Hotel A"]
    assert all(rate["total"]["currency"] == "PKR" for hotel in body["hotels"] for rate in hotel["rates"])
    assert body["hotels"][0]["rates"][0]["total"]["amount_minor"] == 80 * 110 * 280  # USD 80 + 10% at 280
    lookup = {"search_id": body["search_id"], "hotel_id": body["hotels"][1]["id"]}
    rates = post(world, "/v1/integrations/hotels/rates", lookup)
    assert_clean(rates)
    assert rates.json()["hotel"] == body["hotels"][1]
    # Another client of the same agency can't read this client's search.
    assert world.register("secondpartner").status_code == 201
    assert post(world, "/v1/integrations/hotels/rates", lookup, tokens.machine("secondpartner")).status_code == 404
    # Turned off after the search: the rates go at once.
    world.allow("southair")
    assert post(world, "/v1/integrations/hotels/rates", lookup).status_code == 404


def test_group_fares_follow_the_agency(world, monkeypatch):
    from tests.test_provider_testing_status import inventory

    from app.api.routes import group_ticketing as routes

    monkeypatch.setattr(routes, "fetch_all_group_inventory", AsyncMock(return_value=inventory()))
    world.allow("dhillu_sahi", "al_ayyan", "skypass")
    response = world.client.get("/v1/integrations/group-ticketing/inventory", headers=tokens.machine())
    assert response.status_code == 200
    # Dhillu only: Al Ayyan is Testing, Skypass's fare is in GBP. (Group responses are unchanged by partner search.)
    assert len(response.json()["data"]) == 1
    assert not {"supplier", "supplier_cost", "pnr", "group_source", "subparts"} & set(response.json()["data"][0]["tickets"][0])


def _everything(world, headers):
    return [post(world, FLIGHTS_URL, FLIGHT_BODY, headers).status_code,
            post(world, HOTELS_URL, HOTEL_BODY, headers).status_code,
            post(world, "/v1/integrations/hotels/destinations", {"query": "Dubai"}, headers).status_code,
            post(world, "/v1/integrations/hotels/rates", {"search_id": "x" * 12, "hotel_id": "y" * 12}, headers).status_code,
            world.client.get("/v1/integrations/group-ticketing/inventory", headers=headers).status_code]


@pytest.mark.parametrize("change", [
    "UPDATE agencies SET status = 'suspended' WHERE id = 'ag-partner'",
    "UPDATE agency_applications SET status = 'pending_review' WHERE agency_id = 'ag-partner'",
    "DELETE FROM agency_integrations",
])
def test_suspended_unapproved_or_removed_is_refused_at_once(world, change):
    world.connection.execute(text(change))
    assert _everything(world, tokens.machine()) == [403] * 5
    assert world.southair.search.await_count == world.hotels.search_region.await_count == 0


def test_revoking_refuses_at_once_and_register_and_revoke_are_audited(world):
    url = f"/v1/admin/agency-integrations/{tokens.PARTNER}/revoke"
    assert world.client.post(url, headers=tokens.machine()).status_code == 401  # a client can't revoke or restore
    assert world.register("sneaky").status_code == 201
    assert world.client.post("/v1/admin/agency-integrations", headers=tokens.machine(),
                             json={"client_id": "x1", "agency_id": OTHER, "scopes": [tokens.FLIGHTS]}).status_code == 401
    assert world.client.post(url, headers=world.admin).status_code == 204
    assert world.client.post(url, headers=world.admin).status_code == 204
    assert _everything(world, tokens.machine()) == [403] * 5
    assert world.register().status_code == 409
    rows = world.connection.execute(text("SELECT action, entity_id, after FROM finance_audit_log ORDER BY id")).all()
    assert [(row[0], row[1], row[2]["client_id"]) for row in rows] == [
        ("partner_client_registered", AGENCY, tokens.PARTNER),
        ("partner_client_registered", AGENCY, "sneaky"),
        ("partner_client_revoked", AGENCY, tokens.PARTNER),
    ]
    assert "secret" not in json.dumps([row[2] for row in rows])


def test_registration_accepts_only_configured_scopes(world):
    assert world.register("flightsonly", (tokens.FLIGHTS,)).status_code == 201
    assert world.register("madeup", ("test-api/book",)).status_code == 422
    assert post(world, HOTELS_URL, HOTEL_BODY, tokens.machine("flightsonly")).status_code == 403
    assert post(world, FLIGHTS_URL, FLIGHT_BODY, tokens.machine("flightsonly")).status_code == 200
