"""travelian#380, the rules that need no database: off by default, Testing status, never for the website, no supplier call."""

import asyncio
import inspect
from datetime import date
from types import SimpleNamespace

import pytest

from app.core.field_visibility import ALL, BackOfficeUser
from app.services import live_flights, suppliers, travelian_test
from app.vendors.flights.travelian_test import fares

TEST = "travelian_test"


@pytest.fixture(autouse=True)
def stored(monkeypatch):
    rows: dict = {}
    monkeypatch.setattr(suppliers, "_settings", rows)
    monkeypatch.setattr(suppliers, "_settings_until", float("inf"))
    return rows


def user(role, providers=()):
    return BackOfficeUser("u-1", role, ALL, providers=frozenset(providers))


def test_off_and_testing_until_a_super_admin_turns_it_on(stored):
    assert asyncio.run(suppliers.enabled(TEST)) is False and suppliers.on_now(TEST) is False
    assert suppliers.status_of(TEST) == "testing"
    assert asyncio.run(suppliers.enabled("southair")) is True  # others: as before
    for role in ("super_admin", "admin"):
        assert asyncio.run(travelian_test.available(user(role))) is False


@pytest.mark.agency_access
def test_an_agency_needs_it_live_and_turned_on_for_the_agency(stored):
    agency = user("agency_owner", [TEST])
    stored[TEST] = {"enabled": True}
    assert not suppliers.visible_to(TEST, agency) and not suppliers.visible_to(TEST, user("staff"))  # Testing
    assert suppliers.visible_to(TEST, user("super_admin"))
    stored[TEST] = {"enabled": True, "status": "live"}
    assert suppliers.visible_to(TEST, agency)
    assert not suppliers.visible_to(TEST, user("agency_owner"))  # not turned on for this agency


@pytest.mark.parametrize("role", ["website", "customer", None])
def test_never_for_the_website_even_when_live(stored, role):
    stored[TEST] = {"enabled": True, "status": "live"}
    assert suppliers.visible_to(TEST, role) is False


def test_only_the_signed_in_search_route_asks_for_test_fares():
    from pathlib import Path

    assert inspect.signature(live_flights.search).parameters["include_test"].default is False
    app = Path(live_flights.__file__).parents[1]
    callers = [p.relative_to(app).as_posix() for p in app.rglob("*.py") if "include_test=True" in p.read_text()]
    assert callers == ["api/routes/live_ticketing.py"]


def test_the_provider_has_no_way_to_call_a_supplier():
    for module in (travelian_test, fares):
        source = inspect.getsource(module)
        for word in ("httpx", "requests.", "aiohttp", "urllib", "client_factory", "configured_client"):
            assert word not in source, f"{module.__name__}: {word}"


def test_three_fares_per_search_covering_the_scenarios():
    found = fares.flights("ISB", "LHE", date(2027, 1, 5))
    assert [f.airline_name for f in found] == ["AirSial", "Fly Jinnah", "PIA"]
    assert [f.stops for f in found] == [0, 1, 2]
    names = {fare.name for flight in found for fare in flight.fares}
    assert names == {fares.SUCCESS, fares.PRICE_CHANGE, fares.HOLD_EXPIRES, fares.ISSUE_FAILS, fares.ISSUE_UNKNOWN}
    assert all(name.startswith("TEST ") for name in names)


def test_the_price_change_fare_costs_more_when_checked_again(monkeypatch):
    from app.services.live_flights import FareRef
    from app.vendors.flights.southair import normalize

    ref = FareRef("outbound", "KHILHE", "x", fares.PRICE_CHANGE, "", normalize.Amount(11_000, "PKR"), {}, provider=TEST)
    fresh, currency, priced, _ = travelian_test.price_selection(SimpleNamespace(adults=1, children=0, infants=0), [ref])
    assert (currency, priced) == ("PKR", [("ADT", 1, 1_200_000)]) and fresh[0].adult_total.value == 12_000
