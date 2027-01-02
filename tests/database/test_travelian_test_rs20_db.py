"""travelian#432 against PostgreSQL: the Rs 20 test flight and test group, its three Super Admin switches (no migration), bank
transfer or wallet only (never a card), and no real money, total or report touched. Every supplier call is forbidden."""

import asyncio
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import UUID

import pytest
import sqlalchemy as sa

from app.core.config import settings
from app.core.field_visibility import ALL, NONE, BackOfficeUser
from app.db import booking_payments, finance, finance_ops, group_holds as group_store, payment_accounts, test_ledger
from app.schemas.flights import FlightSearchRequest, SearchLeg
from app.schemas.group_holds import GroupHoldRequest
from app.schemas.live_flights import HoldContact, HoldPassenger, HoldRequest
from app.services import flight_holds, group_hold_expiry, group_holds, group_ticketing, live_flights, public_booking, suppliers
from app.services.group_ticketing import find_ticket, group_ticket_id
from app.vendors.flights.travelian_test import fares
from app.vendors.group_ticketing.travelian_test import inventory
from tests.database.test_travelian_test_provider_db import (ACTOR, ADMIN, LATER, account, hold, money, pay, ready, row, search,  # noqa: F401
                                                            switches, turn_on)

WEBSITE = BackOfficeUser("website", "website", NONE)
PEOPLE = [{"type": "ADT", "title": "MR", "first_name": "Ali", "last_name": "Khan", "date_of_birth": "1990-01-01", "id_type": "PSPT",
           "document_number": "AB1234567", "document_country": "PAK", "nationality": "PAK", "document_expiry": "2035-01-01"},
          {"type": "ADT", "title": "MRS", "first_name": "Sana", "last_name": "Khan", "date_of_birth": "1992-02-02", "id_type": "PSPT",
           "document_number": "CD7654321", "document_country": "PAK", "nationality": "PAK", "document_expiry": "2035-01-01"}]
CONTACT = {"first_name": "Ali", "last_name": "Khan", "email": "a@example.invalid", "phone_code": "92", "phone": "3001234567"}


def run(coroutine):
    return asyncio.run(coroutine)


def one_fare(view, name=fares.SUCCESS, journey=0):
    return next(f for flight in view.journeys[journey].flights for f in flight.fares if f.name == name)


def quote_total(view, fare_ids, viewer=ADMIN):
    return run(live_flights.reprice(view.search_id, fare_ids, viewer)).selling_total.amount_minor


@pytest.fixture(autouse=True)
def markup(monkeypatch):
    """A real markup is set: it must never touch Rs 20."""
    monkeypatch.setattr(settings, "flight_markup_percent", Decimal("10"))
    monkeypatch.setattr(settings, "flight_markup_fixed_minor", 5_000)
    monkeypatch.setattr(settings, "group_ticketing_markup_percent", Decimal("10"))
    monkeypatch.setattr(settings, "group_ticketing_markup_fixed_minor", 5_000)


# ---------- Rs 20 ----------

def test_one_way_costs_rs_20_each_passenger_whatever_markup_is_set(ready):
    turn_on(ready)
    view = search()
    assert {f.selling_price.amount_minor for flight in view.journeys[0].flights for f in flight.fares} == {2_000}
    assert quote_total(view, [one_fare(view).id]) == 2_000
    request = FlightSearchRequest(origin="KHI", destination="LHE", departure_date=LATER, adults=2, children=1, infants=1)
    many = run(live_flights.search(request, ADMIN, include_test=True))
    fare = one_fare(many)
    assert fare.total_price.amount_minor == 8_000  # 2 adults + 1 child + 1 infant, Rs 20 each
    assert quote_total(many, [fare.id]) == 8_000


def test_round_trip_and_multi_city_still_cost_rs_20_in_all_per_passenger(ready):
    turn_on(ready)
    back = LATER + timedelta(days=5)
    trip = run(live_flights.search(FlightSearchRequest(origin="KHI", destination="LHE", departure_date=LATER, return_date=back, adults=1),
                                   ADMIN, include_test=True))
    out, home = one_fare(trip, journey=0), one_fare(trip, journey=1)
    assert quote_total(trip, [out.id, home.id]) == 2_000
    legs = [SearchLeg(origin="KHI", destination="LHE", departure_date=LATER), SearchLeg(origin="LHE", destination="ISB", departure_date=back),
            SearchLeg(origin="ISB", destination="KHI", departure_date=back + timedelta(days=2))]
    multi = run(live_flights.search(FlightSearchRequest(origin="KHI", destination="LHE", departure_date=LATER, legs=legs, adults=1),
                                    ADMIN, include_test=True))
    option = multi.itineraries[0].fares[0]
    assert option.total_price.amount_minor == 2_000
    assert quote_total(multi, option.fare_ids) == 2_000


def test_a_real_fare_is_not_discounted_to_rs_20(ready):
    """Rs 20 is only ever the test provider's: the same markup still prices any other provider's fare."""
    assert live_flights.sell(2_000) == 2_200 + 5_000 and live_flights.sell(2_000, exact=True) == 2_000
    assert live_flights.selling_by_type([("ADT", 1)], {"ADT": 2_000}) == [("ADT", 1, 7_200)]


def test_the_test_flight_has_a_test_badge_and_no_supplier_name_for_customers_and_agencies(ready):
    turn_on(ready)
    switches(ready, website=True)
    for viewer in (WEBSITE, BackOfficeUser("agency", "agency_owner", NONE, providers=frozenset({"travelian_test"}))):
        fares_seen = [f for j in search(viewer).journeys for flight in j.flights for f in flight.fares]
        assert fares_seen and all(f.test and not f.supplier and not f.supplier_cost for f in fares_seen)
        assert "travelian_test" not in search(viewer).model_dump_json() and "Travelian Test" not in search(viewer).model_dump_json()
    assert {f.supplier for j in search().journeys for flight in j.flights for f in flight.fares} == {"travelian_test"}


# ---------- switches ----------

def test_with_every_switch_off_nothing_is_shown_priced_held_or_listed(ready):
    turn_on(ready)
    view = search()
    fare = one_fare(view)
    switches(ready, admin=False, agency=False, website=False)
    assert not any(f.test for j in search().journeys for flight in j.flights for f in flight.fares)
    with pytest.raises(live_flights.RepriceError) as error:  # a fare seen a minute ago can't be priced once it is off
        run(live_flights.reprice(view.search_id, [fare.id], ADMIN))
    assert error.value.code == "fare_gone"
    assert not any(vendor == "travelian_test" for vendor, _ in group_ticketing.get_group_inventory_vendors())
    assert money(ready) == {name: 0 for name in money(ready)}


def test_the_agency_switch_and_the_per_agency_provider_both_apply(ready):
    turn_on(ready)
    agency = BackOfficeUser("ag", "agency_owner", NONE, providers=frozenset({"travelian_test"}))
    assert any(f.test for j in search(agency).journeys for flight in j.flights for f in flight.fares)
    switches(ready, agency=False)
    assert not any(f.test for j in search(agency).journeys for flight in j.flights for f in flight.fares)
    assert any(f.test for j in search().journeys for flight in j.flights for f in flight.fares)  # staff unaffected


def test_the_switches_are_saved_by_super_admin_only_and_audited(ready):
    from app.api.routes import suppliers as route
    from app.schemas.suppliers import TestFlightSwitchesChange

    admin = SimpleNamespace(user_id=ACTOR, role="super_admin")
    assert route._switches().model_dump() == {"admin_panel": True, "agencies": True, "website": False, "price_minor": 2000}  # the defaults
    saved = run(route.change_test_flight_switches(TestFlightSwitchesChange(website=True, agencies=False), admin))
    assert saved.model_dump() == {"admin_panel": True, "agencies": False, "website": True, "price_minor": 2000}
    assert ready.scalar(sa.text("SELECT count(*) FROM finance_audit_log WHERE action IN ('supplier_turned_on', 'supplier_turned_off')"
                                " AND entity_id IN ('travelian_test_agency', 'travelian_test_website')")) == 2
    assert not [r for r in route.router.routes if getattr(r, "path", "").endswith("/test-flight")
                and "require_super_admin" not in str(getattr(r, "dependant", ""))]


# ---------- website: bank transfer only, never a card ----------

def website_search(request):
    public_booking.forget_flight_prices()
    return run(public_booking.search_flights(request))


@pytest.fixture
def bank(monkeypatch):
    async def methods():
        return SimpleNamespace(bank_transfer=True, jazzcash=True, card=True)

    monkeypatch.setattr(public_booking, "payment_methods", methods)
    monkeypatch.setattr(public_booking, "payfast_on", AsyncMock(return_value=True))
    monkeypatch.setattr(public_booking, "alfalah_on", AsyncMock(return_value=True))
    monkeypatch.setattr(settings, "public_flight_booking_enabled", False)  # the test flight is held whatever this says


def test_the_website_sees_it_only_with_its_switch_and_books_it_by_bank_transfer(ready, bank):
    turn_on(ready)
    request = FlightSearchRequest(origin="KHI", destination="LHE", departure_date=LATER, adults=1)
    assert not any(f.test for j in website_search(request).journeys for flight in j.flights for f in flight.fares)  # off by default
    switches(ready, website=True)
    view = website_search(request)
    fare = one_fare(view)
    assert fare.test and fare.selling_price.amount_minor == 2_000
    options = run(public_booking.flight_payment_options(view.search_id, [fare.id]))
    assert (options.held, options.card, options.alfalah, options.bank_transfer, options.jazzcash) == (True, False, False, True, False)
    body = dict(search_id=view.search_id, fare_ids=[fare.id], contact=HoldContact(**CONTACT), passengers=[HoldPassenger(**PEOPLE[0])])
    for method in ("card", "jazzcash", "book_only"):
        with pytest.raises(public_booking.PublicError) as error:
            run(public_booking.request_flight(public_booking.PublicFlightRequest(**body, payment_method=method)))
        assert error.value.code == "method_unavailable"
    created = run(public_booking.request_flight(public_booking.PublicFlightRequest(**body, payment_method="bank_transfer")))
    reference = created.reference
    assert reference.startswith("TRV-TEST-") and created.booking.total.amount_minor == 2_000 and created.booking.can_pay is False
    for starter in (public_booking.start_payment, public_booking.start_alfalah_payment):
        with pytest.raises(public_booking.PublicError) as error:
            run(starter(reference, created.access_token))
        assert error.value.code == "not_payable"
    assert ready.scalar(sa.text("SELECT count(*) FROM payfast_attempts")) == 0
    # Staff confirm the bank transfer by hand: it lands in the test ledger, and the real money tables stay empty.
    pay(reference, 2_000, account())
    assert test_ledger.paid_minor(ready, row(ready, reference)["id"]) == 2_000
    assert money(ready) == {name: 0 for name in money(ready)}


def test_the_website_cannot_book_it_when_its_switch_is_off(ready, bank):
    turn_on(ready)
    switches(ready, website=True)
    request = FlightSearchRequest(origin="KHI", destination="LHE", departure_date=LATER, adults=1)
    view = website_search(request)
    fare = one_fare(view)
    switches(ready, website=False)
    public_booking.forget_flight_prices()
    body = dict(search_id=view.search_id, fare_ids=[fare.id], contact=HoldContact(**CONTACT), passengers=[HoldPassenger(**PEOPLE[0])])
    with pytest.raises(public_booking.PublicError):
        run(public_booking.request_flight(public_booking.PublicFlightRequest(**body, payment_method="bank_transfer")))
    assert ready.scalar(sa.text("SELECT count(*) FROM bookings")) == 0


# ---------- the test group ----------

def group_request(ticket_id, passengers=PEOPLE, adults=2):
    return GroupHoldRequest(fare_terms_acknowledged=True, ticket_id=UUID(ticket_id), adults=adults, passengers=passengers,
                            contact={"full_name": "Ali Khan", "phone": "+92 300 1234567", "email": "a@example.invalid"})


def a_ticket(viewer=ADMIN):
    run(suppliers.current())
    groups = group_ticketing.for_viewer(run(group_ticketing.fetch_all_group_inventory()), viewer)
    return groups[0].tickets[0]


def test_the_test_group_hold_release_payment_issue_and_seat_count(ready):
    turn_on(ready)
    ticket = a_ticket()
    assert ticket.remaining == inventory.SEATS and ticket.vendor == "travelian_test"
    tid = group_ticket_id(ticket)
    held = run(group_holds.hold(group_request(tid), ADMIN))
    assert held.booking_id.startswith("TRV-TEST-") and held.pnr.startswith("TEST") and held.status == "held"
    assert held.total.amount_minor == 4_000 and held.price_per_adult.amount_minor == 2_000  # 2 adults x Rs 20, no markup
    assert a_ticket().remaining == inventory.SEATS - 2  # the hold took two seats
    released = run(group_holds.release(held.booking_id, ADMIN))
    assert released.status == "released"
    assert a_ticket().remaining == inventory.SEATS  # and the release gave them back

    again = run(group_holds.hold(group_request(tid), ADMIN))
    assert a_ticket().remaining == inventory.SEATS - 2
    ready.execute(sa.text("UPDATE bookings SET hold_expires_at = now() - interval '1 minute' WHERE reference = :r"), {"r": again.booking_id})
    assert a_ticket().remaining == inventory.SEATS  # a hold past its time gives its seats back
    run(group_hold_expiry.run_once())
    assert row(ready, again.booking_id)["booking_status"] == "expired"

    last = run(group_holds.hold(group_request(tid), ADMIN))
    pay(last.booking_id, 4_000, account())
    assert run(group_holds.read(last.booking_id, ADMIN)).amount_paid.amount_minor == 4_000
    result = run(group_holds.issue(last.booking_id, ADMIN))
    assert result.result == "issued"
    assert money(ready) == {name: 0 for name in money(ready)}  # no real money touched
    assert ready.scalar(sa.text("SELECT count(*) FROM booking_payments")) == 0


def test_the_test_group_is_shown_only_where_its_switch_is_on_and_never_to_a_partner(ready):
    turn_on(ready)
    assert [g.vendor for g in group_ticketing.for_viewer(run(group_ticketing.fetch_all_group_inventory()), "website")] == []
    switches(ready, website=True)
    run(suppliers.current())
    shown = group_ticketing.for_viewer(run(group_ticketing.fetch_all_group_inventory()), "website")
    assert shown and all(t.vendor == "travelian_test" for g in shown for t in g.tickets)
    assert group_ticketing.for_customers(run(group_ticketing.fetch_all_group_inventory())) == []  # a partner machine / no viewer
    agency = BackOfficeUser("ag", "agency_owner", NONE, providers=frozenset({"travelian_test"}))
    assert group_ticketing.for_viewer(run(group_ticketing.fetch_all_group_inventory(viewer=agency)), agency)
    switches(ready, admin=False, agency=False, website=False)
    run(suppliers.current())
    with pytest.raises(group_ticketing.GroupInventoryUnavailable):
        run(group_ticketing.fetch_all_group_inventory())  # every switch off: as before (no supplier configured here)


def test_the_test_group_view_has_the_badge_and_no_supplier_for_customers(ready):
    from app.services.group_ticketing_view import inventory_view

    turn_on(ready)
    switches(ready, website=True)
    run(suppliers.current())
    groups = group_ticketing.for_viewer(run(group_ticketing.fetch_all_group_inventory()), "website")
    body = inventory_view(groups, NONE).model_dump(mode="json", exclude_none=True)
    first = body["data"][0]["tickets"][0]
    assert first["test"] is True and first["selling_price"]["amount_minor"] == 2_000 and "supplier" not in first
    assert "travelian_test" not in str(body) and "Travelian Test" not in str(body)
    staff = inventory_view(group_ticketing.for_viewer(run(group_ticketing.fetch_all_group_inventory()), ADMIN), ALL).model_dump(mode="json", exclude_none=True)
    assert staff["data"][0]["tickets"][0]["supplier"] == "travelian_test"


def test_a_test_group_booking_never_enters_totals_or_reports(ready):
    from app.api.routes.admin_dashboard import _read_bookings

    turn_on(ready)
    ticket = a_ticket()
    held = run(group_holds.hold(group_request(group_ticket_id(ticket)), ADMIN))
    assert [b.booking_id for b in _read_bookings()] == [] and [b.booking_id for b in _read_bookings(include_test=True)] == [held.booking_id]
    assert finance_ops.account_balances() is not None
