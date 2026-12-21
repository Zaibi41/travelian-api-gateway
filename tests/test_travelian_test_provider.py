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


SWITCH = {"admin": TEST, "agency": "travelian_test_agency", "website": "travelian_test_website"}


def switch(stored, admin=None, agency=None, website=None):
    for surface, value in (("admin", admin), ("agency", agency), ("website", website)):
        if value is not None:
            stored[SWITCH[surface]] = {"enabled": value}


def everyone(providers=(TEST,)):
    return {"super_admin": user("super_admin"), "admin": user("admin"), "staff": user("staff"),
            "agency_owner": user("agency_owner", providers), "agency_staff": user("agency_staff", providers),
            "website": "website", "customer": "customer", "nobody": None}


def seen(stored_viewers=None):
    return {name: suppliers.visible_to(TEST, viewer) for name, viewer in (stored_viewers or everyone()).items()}


@pytest.mark.agency_access
def test_defaults_are_on_for_staff_and_test_agencies_and_off_for_the_website(stored):
    assert seen() == {"super_admin": True, "admin": True, "staff": True, "agency_owner": True, "agency_staff": True,
                      "website": False, "customer": False, "nobody": False}
    assert not suppliers.visible_to(TEST, user("agency_owner"))  # not a test agency: the provider isn't turned on for it
    assert suppliers.test_any_on() is True


@pytest.mark.agency_access
def test_every_switch_off_shows_it_to_nobody_which_is_how_it_was_before(stored):
    switch(stored, admin=False, agency=False, website=False)
    assert not any(seen().values()) and suppliers.test_any_on() is False
    for role in ("super_admin", "admin"):
        assert asyncio.run(travelian_test.available(user(role))) is False


@pytest.mark.agency_access
@pytest.mark.parametrize("which", ["admin", "agency", "website"])
def test_each_switch_opens_only_its_own_surface(stored, which):
    switch(stored, admin=False, agency=False, website=False)
    switch(stored, **{which: True})
    shown = {"admin": {"super_admin", "admin", "staff"}, "agency": {"agency_owner", "agency_staff"}, "website": {"website"}}[which]
    assert {name for name, on in seen().items() if on} == shown


@pytest.mark.agency_access
def test_the_status_does_not_matter_and_others_are_untouched(stored):
    stored[TEST] = {"enabled": True, "status": "testing"}
    assert suppliers.visible_to(TEST, user("agency_owner", [TEST]))
    assert suppliers.default_status(TEST) == "live" and suppliers.default_enabled(TEST) is True
    assert suppliers.default_enabled("travelian_test_website") is False
    assert asyncio.run(suppliers.enabled("southair")) is True
    stored["kyte"] = {"enabled": True}  # a Testing supplier: still Super Admin and Admin only, as before
    assert not suppliers.visible_to("kyte", user("staff")) and suppliers.visible_to("kyte", user("super_admin"))


def test_a_partner_machine_never_gets_it(stored):
    from app.core.agency_user import PartnerViewer

    switch(stored, admin=True, agency=True, website=True)
    partner = PartnerViewer.__new__(PartnerViewer)
    assert asyncio.run(travelian_test.available(partner)) is False


def test_only_the_search_routes_with_a_switch_ask_for_test_fares():
    from pathlib import Path

    assert inspect.signature(live_flights.search).parameters["include_test"].default is False
    app = Path(live_flights.__file__).parents[1]
    callers = sorted(p.relative_to(app).as_posix() for p in app.rglob("*.py") if "include_test=True" in p.read_text())
    # The signed-in search (admin panel and agency accounts) and the public website's (its own switch, off by default).
    assert callers == ["api/routes/live_ticketing.py", "services/public_booking.py"]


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

    ref = FareRef("outbound", "KHILHE", "x", fares.PRICE_CHANGE, "", normalize.Amount(20, "PKR"), {}, provider=TEST)
    fresh, currency, priced, _ = travelian_test.price_selection(SimpleNamespace(adults=1, children=0, infants=0), [ref])
    assert (currency, priced) == ("PKR", [("ADT", 1, 3_000)]) and fresh[0].adult_total.value == 30


def test_every_test_fare_costs_rs_20_per_passenger_whatever_the_trip():
    one_way = fares.flights("ISB", "LHE", date(2027, 1, 5))
    assert {fare.adult_minor for flight in one_way for fare in flight.fares} == {2_000}
    assert fares.cost_each(2_000) == {"ADT": 2_000, "CHD": 2_000, "INF": 2_000}
    # Round trip: two directions share the Rs 20; multi-city: its legs do, the first one takes the remainder.
    assert [fares.share(2, 0), fares.share(2, 1)] == [1_000, 1_000]
    for legs in (2, 3, 4, 5, 6):
        assert sum(fares.share(legs, index) for index in range(legs)) == 2_000
    legs = [fares.flights("LHE", "DXB", date(2027, 1, 5), 3, number)[0].fares[0].adult_minor for number in range(3)]
    assert sum(legs) == 2_000


def test_no_markup_or_rule_is_added_to_a_test_fare_and_real_fares_are_as_before(monkeypatch):
    from decimal import Decimal

    from app.core.config import settings

    monkeypatch.setattr(settings, "flight_markup_percent", Decimal("10"))
    monkeypatch.setattr(settings, "flight_markup_fixed_minor", 5_000)
    assert live_flights.sell(2_000, exact=True) == 2_000
    assert live_flights.selling_by_type([("ADT", 2), ("CHD", 1), ("INF", 1)], fares.cost_each(2_000), exact=True) == \
        [("ADT", 2, 2_000), ("CHD", 1, 2_000), ("INF", 1, 2_000)]
    # A real fare keeps its markup: Rs 20 is never a discount on it.
    assert live_flights.sell(1_000_000) == 1_105_000 and live_flights.sell(1_000_000) == live_flights.sell(1_000_000, exact=False)
    assert live_flights.sell(2_000) != 2_000


def test_the_group_test_ticket_costs_rs_20_with_no_markup_and_real_group_fares_keep_theirs(monkeypatch):
    from decimal import Decimal

    from app.core.config import settings
    from app.schemas.group_ticketing import GroupTicket
    from app.services import group_ticketing_view as view
    from app.vendors.group_ticketing.travelian_test import inventory

    monkeypatch.setattr(settings, "group_ticketing_markup_percent", Decimal("10"))
    monkeypatch.setattr(settings, "group_ticketing_markup_fixed_minor", 5_000)
    ticket = inventory.tickets(date(2027, 1, 1), {})[0].tickets[0]
    assert view.selling_price(view.supplier_cost(ticket), ticket).amount_minor == 2_000
    real = GroupTicket(vendor="skypass", price="20", currency="PKR")
    assert view.selling_price(view.supplier_cost(real), real).amount_minor > 2_000


def test_seats_left_come_from_the_held_seats():
    from app.vendors.group_ticketing.travelian_test import inventory

    groups = inventory.tickets(date(2027, 1, 1), {"2027-01-08": 4})
    left = {g.tickets[0].departure_date: g.tickets[0].remaining for g in groups}
    assert left["2027-01-08"] == inventory.SEATS - 4 and left["2027-01-09"] == inventory.SEATS
    assert inventory.tickets(date(2027, 1, 1), {"2027-01-08": 99})[0].tickets[0].remaining == 0


def test_a_test_flight_is_never_paid_by_card_on_the_website():
    from app.services import public_booking

    assert public_booking.card_allowed(TEST) is False
    assert public_booking._flight_hold_allowed(SimpleNamespace(provider=TEST)) is True
    for starter in (public_booking.start_payment, public_booking.start_alfalah_payment):
        with pytest.raises(public_booking.PublicError) as caught:
            asyncio.run(starter("TRV-TEST-ABC123", "token"))
        assert caught.value.code == "not_payable"


def test_website_payment_options_for_a_test_fare_are_bank_transfer_only(monkeypatch):
    from app.services import public_booking

    ref = SimpleNamespace(provider=TEST, segment={})
    monkeypatch.setattr(live_flights, "get_session", lambda *_: object())
    monkeypatch.setattr(live_flights, "_selected_refs", lambda *_: [ref])

    async def methods():
        return SimpleNamespace(bank_transfer=True, jazzcash=True)

    monkeypatch.setattr(public_booking, "payment_methods", methods)
    options = asyncio.run(public_booking.flight_payment_options("s" * 10, ["f"]))
    assert (options.held, options.card, options.alfalah, options.bank_transfer, options.jazzcash) == (True, False, False, True, False)


def test_website_search_is_the_same_call_as_before_unless_its_switch_is_on(stored, monkeypatch):
    from datetime import datetime, timedelta, timezone

    from app.schemas.flights import FlightSearchRequest
    from app.services import public_booking

    calls = []

    async def fake_search(request, viewer, **kwargs):
        calls.append(kwargs)
        return SimpleNamespace(status="complete", journeys=[], expires_at=datetime.now(timezone.utc) + timedelta(minutes=10))

    monkeypatch.setattr(live_flights, "search", fake_search)
    monkeypatch.setattr(public_booking, "_remember_lowest", lambda *_: None)
    request = FlightSearchRequest(origin="KHI", destination="LHE", departure_date=date(2030, 1, 5), adults=1)
    public_booking.forget_flight_prices()
    asyncio.run(public_booking.search_flights(request))
    assert calls == [{}]  # off by default: no include_test, as before
    switch(stored, website=True)
    public_booking.forget_flight_prices()
    asyncio.run(public_booking.search_flights(request))
    assert calls[-1] == {"include_test": True}
    public_booking.forget_flight_prices()
