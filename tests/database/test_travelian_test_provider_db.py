"""travelian#380 end to end against PostgreSQL: search, price, hold, pay, approve, issue, cancel and refund a test fare
with every supplier call forbidden, and no real money, total, ledger or report changed."""

import asyncio
from datetime import date, datetime, timedelta, timezone

import httpx
import pytest
import sqlalchemy as sa

from app.api.routes.admin_dashboard import _read_bookings
from app.core.field_visibility import ALL, NONE, BackOfficeUser, resolve_actions
from app.db import (agency_wallets, booking_payments, booking_people, bookings, duplicate_bookings, finance, finance_ops,
                    finance_payments, payment_accounts, test_ledger)
from app.schemas.live_flights import HoldContact, HoldPassenger, HoldRequest
from app.schemas.flights import FlightSearchRequest
from app.services import flight_holds, issuance, live_flights, suppliers, travelian_test
from app.vendors.flights.travelian_test import fares

ACTOR = "00000000-0000-0000-0000-000000000380"
ADMIN = BackOfficeUser(ACTOR, "super_admin", ALL, resolve_actions("super_admin", set()))
MONEY = ("booking_payments", "refunds", "supplier_charges", "supplier_wallet_entries", "agency_wallet_entries", "journals",
         "payment_fees", "booking_supplier_billing", "booking_payment_shortfalls", "payment_slips", "payfast_attempts")
LATER = date.today() + timedelta(days=40)


@pytest.fixture
def ready(database, monkeypatch):
    connection, metadata, _ = database
    connection.execute(metadata.tables["users"].insert().values(id=ACTOR, cognito_issuer="https://t.invalid", cognito_sub="t380"))

    async def no_network(*_args, **_kwargs):
        raise AssertionError("a test booking must never call a supplier")

    monkeypatch.setattr(httpx.AsyncClient, "send", no_network)
    test_ledger.forget()
    # These tests switch the other suppliers off. The settings cache keeps its last values when a later test has no database,
    # so it gets its own empty one here and the original is put back afterwards.
    monkeypatch.setattr(suppliers, "_settings", {})
    suppliers.forget()
    live_flights._sessions.clear()
    yield connection
    test_ledger.forget()
    suppliers.forget()


def turn_on(connection, status="testing"):
    connection.execute(sa.text(
        "INSERT INTO supplier_settings (code, enabled, priority, environment, status) VALUES ('travelian_test', true, 100, 'live', :s)"
        " ON CONFLICT (code) DO UPDATE SET enabled = true, status = :s"), {"s": status})
    connection.execute(sa.text("UPDATE supplier_settings SET enabled = false WHERE code <> 'travelian_test'"))
    for code in ("southair", "sooperfare", "kyte", "hitit"):
        connection.execute(sa.text(
            "INSERT INTO supplier_settings (code, enabled, priority, environment) VALUES (:c, false, 100, 'live')"
            " ON CONFLICT (code) DO UPDATE SET enabled = false"), {"c": code})
    suppliers.forget()


def search(viewer=ADMIN, include_test=True):
    request = FlightSearchRequest(origin="KHI", destination="LHE", departure_date=LATER, adults=1)
    return asyncio.run(live_flights.search(request, viewer, include_test=include_test))


def hold(fare_name=fares.SUCCESS):
    view = search()
    fare = next(f for flight in view.journeys[0].flights for f in flight.fares if f.name == fare_name)
    quote = asyncio.run(live_flights.reprice(view.search_id, [fare.id], ADMIN))
    request = HoldRequest(
        quote_id=quote.quote_id, confirmed_total=quote.selling_total, accept_price_change=True,
        contact=HoldContact(first_name="Ali", last_name="Khan", email="a@example.invalid", phone_code="92", phone="3001234567"),
        passengers=[HoldPassenger(type="ADT", title="MR", first_name="Ali", last_name="Khan", date_of_birth=date(1990, 1, 1),
                                  id_type="PSPT", document_number="AB1234567", document_country="PAK", nationality="PAK",
                                  document_expiry=LATER + timedelta(days=900))])
    return asyncio.run(flight_holds.hold(request, ADMIN))


def money(connection):
    existing = [t for t in MONEY if connection.scalar(sa.text("SELECT to_regclass(:t) IS NOT NULL"), {"t": t})]
    return {t: connection.scalar(sa.text(f"SELECT count(*) FROM {t}")) for t in existing}


def account():
    return payment_accounts.add("bank_transfer", "Test Bank").id


def pay(reference, total, account_id):
    return booking_payments.record(reference, amount_minor=total, currency="PKR", method="bank_transfer", account_id=account_id,
                                   payer_reference=None, received_at=datetime.now(timezone.utc), actor_user_id=ACTOR)


def row(connection, reference):
    return connection.execute(sa.text("SELECT * FROM bookings WHERE reference = :r"), {"r": reference}).mappings().one()


def switches(connection, admin=True, agency=True, website=False):
    """The three Super Admin switches (supplier_settings rows, no migration), as the route saves them."""
    for code, on in (("travelian_test", admin), ("travelian_test_agency", agency), ("travelian_test_website", website)):
        connection.execute(sa.text(
            "INSERT INTO supplier_settings (code, enabled, priority, environment, status) VALUES (:c, :e, 100, 'live', 'live')"
            " ON CONFLICT (code) DO UPDATE SET enabled = :e"), {"c": code, "e": on})
    suppliers.forget()


def test_off_until_a_switch_is_on_and_never_in_a_plain_search(ready):
    switches(ready, admin=False, agency=False, website=False)
    assert not any(f.test for j in search().journeys for flight in j.flights for f in flight.fares)  # every switch off: as before
    turn_on(ready)
    shown = search()
    assert [len(flight.fares) for flight in shown.journeys[0].flights] == [2, 2, 2]
    assert all(f.test for flight in shown.journeys[0].flights for f in flight.fares)
    assert search(include_test=False).journeys == [] or not search(include_test=False).journeys[0].flights
    website = BackOfficeUser("web", "website", NONE)
    assert not any(f.test for j in search(website).journeys for flight in j.flights for f in flight.fares)  # website: off by default
    switches(ready, website=True)
    assert any(f.test for j in search(website).journeys for flight in j.flights for f in flight.fares)
    assert not any(f.supplier for j in search(website).journeys for flight in j.flights for f in flight.fares)  # no supplier name to a guest


def test_hold_pay_approve_issue_and_refund_without_touching_real_money(ready):
    turn_on(ready)
    bank = account()
    before = money(ready)
    accounts_before = finance_ops.account_balances()
    held = hold()
    reference = held.booking_id
    assert reference.startswith("TRV-TEST-") and held.pnr.startswith("TEST")
    saved = row(ready, reference)
    assert saved["is_test_provider"] is True and saved["provider_id"] == "travelian_test"
    total = saved["total_minor"]

    payment, status = pay(reference, total, bank)
    assert status == "paid" and payment.received_into == "Test ledger: Test Bank"
    assert [p.amount_minor for p in booking_people.read(reference).payments] == [total]

    asyncio.run(issuance.request(reference, ADMIN))
    outcome = asyncio.run(issuance.issue(reference, ADMIN))
    assert outcome.result == "issued" and all(t.startswith("TEST") for t in outcome.tickets.values())
    assert row(ready, reference)["booking_status"] == "ticket_issued"

    actor = finance.Actor(ACTOR, "super_admin")
    refund = finance.request_refund(reference, actor, amount_minor=total, method="bank_transfer", reason="test refund")
    assert finance.approve_refund(refund.id, actor).status == "approved"
    done = finance.mark_refund_paid(refund.id, actor, payout_reference="TEST-1", paid_at=datetime.now(timezone.utc))
    assert done.status == "paid"
    assert [r.status for r in finance.booking_finance(reference).refunds] == ["paid"]

    assert money(ready) == before
    assert finance_ops.account_balances() == accounts_before
    # No list behind a total, card or report has it; the Bookings screens do.
    assert [b.booking_id for b in _read_bookings()] == []
    assert [b.booking_id for b in _read_bookings(include_test=True)] == [reference]
    assert bookings.recent_activity(20, include_unrecorded=True) == []
    assert finance_payments.refunds_due() == [] and finance.list_refunds()[1] == 0
    assert duplicate_bookings.travelers_named(["alikhan"]) == []


def test_agency_wallet_payment_leaves_the_wallet_as_it_was(ready):
    turn_on(ready)
    role = ready.execute(sa.text("SELECT id FROM roles WHERE name = 'agency_owner'")).scalar_one()
    ready.execute(sa.text("INSERT INTO agencies (id, name, status) VALUES ('ag-t', 'Test Agency', 'active')"))
    ready.execute(sa.text("UPDATE users SET role_id = :r WHERE id = :u"), {"r": role, "u": ACTOR})
    reference = hold().booking_id
    ready.execute(sa.text("UPDATE bookings SET agency_id = 'ag-t' WHERE reference = :r"), {"r": reference})
    total = row(ready, reference)["total_minor"]
    ledger_before = agency_wallets.account_ledger("ag-t")
    paid, after, status = agency_wallets.pay_booking("ag-t", reference, ACTOR)
    assert (paid, after, status) == (total, 0, "paid")
    assert ready.scalar(sa.text("SELECT count(*) FROM agency_wallet_entries")) == 0
    assert agency_wallets.account_ledger("ag-t") == ledger_before


def test_price_change_hold_expiry_failed_and_unknown_issue_and_cancel(ready):
    turn_on(ready)
    bank = account()
    view = search()
    fare = next(f for flight in view.journeys[0].flights for f in flight.fares if f.name == fares.PRICE_CHANGE)
    quote = asyncio.run(live_flights.reprice(view.search_id, [fare.id], ADMIN))
    assert quote.price_changed

    short = row(ready, hold(fares.HOLD_EXPIRES).booking_id)
    assert short["hold_expires_at"] < datetime.now(timezone.utc) + timedelta(minutes=6)

    for name, result in ((fares.ISSUE_FAILS, "not_issued"), (fares.ISSUE_UNKNOWN, "unknown")):
        reference = hold(name).booking_id
        pay(reference, row(ready, reference)["total_minor"], bank)
        assert asyncio.run(issuance.issue(reference, ADMIN)).result == result

    pending = hold()  # payment pending: simply not paid
    assert row(ready, pending.booking_id)["payment_status"] == "unpaid"
    assert travelian_test.view(pending.booking_id, True)["can_cancel"]
    assert asyncio.run(travelian_test.cancel(pending.booking_id, ACTOR))["state"] == "confirmed"
    assert row(ready, pending.booking_id)["booking_status"] == "cancelled"
    assert money(ready) == {name: 0 for name in money(ready)}


def test_the_database_refuses_real_money_on_a_test_booking(ready):
    turn_on(ready)
    reference = hold().booking_id
    booking_id = row(ready, reference)["id"]
    with pytest.raises(sa.exc.DBAPIError, match="test booking"):
        with ready.begin_nested():
            ready.execute(sa.text("INSERT INTO booking_payments (id, booking_id, amount_minor, currency, method, received_at)"
                                  " VALUES ('x', :b, 1, 'PKR', 'cash', now())"), {"b": booking_id})


def test_the_clear_command_removes_only_test_bookings(ready, monkeypatch):
    from app.cli import clear_test_bookings

    turn_on(ready)
    reference = hold().booking_id
    pay(reference, row(ready, reference)["total_minor"], account())
    from app.db import agencies

    monkeypatch.setattr(clear_test_bookings, "_engine", agencies.application_engine)
    assert clear_test_bookings.main([]) == 0
    assert ready.scalar(sa.text("SELECT count(*) FROM bookings")) == 1
    assert clear_test_bookings.main(["--apply"]) == 0
    assert ready.scalar(sa.text("SELECT count(*) FROM bookings")) == 0
    assert ready.scalar(sa.text("SELECT count(*) FROM test_ledger_entries")) == 0
