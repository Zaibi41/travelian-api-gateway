"""Integrations: a supplier turned off isn't searched; each supplier's answer is remembered; the saved order breaks ties."""

import asyncio
from unittest.mock import AsyncMock, patch

import pytest

from app.core.field_visibility import BackOfficeUser, FieldVisibility
from app.schemas.flights import FlightSearchRequest
from app.services import group_ticketing, live_flights, suppliers
from app.vendors.flights.southair.client import SouthairError
from tests.sooperfare.test_flows import fake_sf
from tests.test_fare_totals import southair

REQUEST = FlightSearchRequest(origin="KHI", destination="LHE", departure_date="2026-12-10", return_date="2026-12-15", adults=2, children=1)
STAFF = BackOfficeUser("u2", "staff", FieldVisibility(supplier_names=True, cost_and_margin=False))


@pytest.fixture(autouse=True)
def clean():
    live_flights._sessions.clear()
    suppliers._settings = {}
    suppliers.forget()
    yield
    suppliers._settings = {}
    suppliers.forget()


def search(stored):
    client, sf = southair(error=SouthairError("timeout")), fake_sf(search="search_return_PA")
    recorded = []
    with patch.object(suppliers, "_load", lambda: stored), patch.object(suppliers, "record", lambda *a: recorded.append(a)):
        suppliers.forget()
        view = asyncio.run(live_flights.search(REQUEST, STAFF, client_factory=lambda: client, sooperfare_factory=lambda: sf))
    return view, client, recorded


def test_all_on_searches_both_and_remembers_each_answer():
    view, client, recorded = search({})
    client.search.assert_awaited_once()
    assert view.status == "complete" and view.notice
    assert [(code, ok) for code, ok, _ in recorded] == [("southair", False), ("sooperfare", True)]


def test_a_supplier_turned_off_is_not_called_and_not_reported_missing():
    view, client, recorded = search({"southair": {"enabled": False}})
    client.search.assert_not_awaited()
    assert view.status == "complete" and view.notice is None
    assert [p.name for p in view.providers] == ["sooperfare"] and [r[0] for r in recorded] == ["sooperfare"]


def test_every_supplier_off_is_unavailable_without_any_call():
    view, client, recorded = search({code: {"enabled": False} for code in ("southair", "sooperfare", "kyte")})
    client.search.assert_not_awaited()
    assert view.status == "unavailable" and recorded == []


def test_rank_uses_the_saved_place_then_the_built_in_one():
    assert [suppliers.rank(code, {}) for code in ("southair", "sooperfare", "kyte", "skypass")] == [1, 2, 3, 2]
    assert suppliers.rank("kyte", {"kyte": {"priority": 1}}) == 1


def test_group_supplier_off_is_not_searched():
    on, off = AsyncMock(return_value=[]), AsyncMock(return_value=[])
    with patch.object(suppliers, "_load", lambda: {"skypass": {"enabled": False}}), patch.object(suppliers, "record", lambda *a: None), \
         patch.object(group_ticketing, "get_group_inventory_vendors", lambda: [("al_haider", on), ("skypass", off)]):
        asyncio.run(group_ticketing.fetch_all_group_inventory())
        on.assert_awaited_once()
        off.assert_not_awaited()
