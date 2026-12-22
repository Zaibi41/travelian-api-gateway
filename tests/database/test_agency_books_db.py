"""travelian#443 against PostgreSQL (migration 0069): an agency's own books, kept apart from other agencies and Travelian."""

import asyncio
from datetime import date, timedelta

import pytest
import sqlalchemy as sa
from fastapi import HTTPException

from app.api.routes import agency_books as routes
from app.api.routes.agency_dashboard import AgencyViewer
from app.db import agency_books as books
from app.services import agency_books as service
from tests.database.test_booking_people import ACTOR

RS = 100
TODAY = books.today()


@pytest.fixture
def two(database):
    connection, metadata, _ = database
    if not connection.execute(sa.text("SELECT 1 FROM users WHERE id=:id"), {"id": ACTOR}).first():
        connection.execute(metadata.tables["users"].insert().values(id=ACTOR, cognito_issuer="https://t.invalid", cognito_sub="s"))
    for agency in ("ag-a", "ag-b"):
        connection.execute(sa.text("INSERT INTO agencies (id, name, status) VALUES (:i, :n, 'active')"), {"i": agency, "n": agency.upper() + " Travels"})
    return "ag-a", "ag-b"


def sale(**changes):
    return {"sold_on": TODAY, "passenger_name": "Ali Khan", "customer_person_id": None, "passengers": 1, "route": "KHI-DXB",
            "airline": None, "pnr": "ABC123", "ticket_number": None, "travel_date": None, "supplier_name": "My consolidator",
            "sale_minor": 50_000 * RS, "cost_minor": 45_000 * RS, "note": None, **changes}


def setup(agency):
    cash = books.add_account(agency, ACTOR, kind="cash", name="Office cash", opening_balance_minor=1_000 * RS)
    sale_id = books.add_sale(agency, ACTOR, sale(), booking_reference=None, received_minor=20_000 * RS, account_id=cash)
    books.save_expense(agency, ACTOR, None, spent_on=TODAY, category="rent", amount_minor=500 * RS, account_id=cash,
                       description=None, receipt_key=None)
    return cash, sale_id


def refused(fn, *args, **kwargs) -> str:
    with pytest.raises(books.Refused) as error:
        fn(*args, **kwargs)
    return error.value.code


def test_one_agency_never_sees_or_changes_another_agencys_rows(two):
    a, b = two
    cash_a, sale_a = setup(a)
    cash_b, _ = setup(b)
    assert [r["id"] for r in books.sales(a)] == [sale_a]
    assert {r["account_id"] for r in books.movements(b)} == {cash_b}
    entry_a = books.movements(a)[0]["id"]
    assert refused(books.sale, b, sale_a) == "not_found"
    assert refused(books.update_sale, b, sale_a, sale()) == "not_found"
    assert refused(books.void_sale, b, sale_a, "x") == "not_found"
    assert refused(books.receive, b, ACTOR, sale_a, amount_minor=1, account_id=cash_b, received_on=TODAY, note=None) == "not_found"
    assert refused(books.void_entry, b, entry_a, "x") == "not_found"
    assert refused(books.add_money, b, ACTOR, kind="money_in", account_id=cash_a, amount_minor=1, entry_date=TODAY, description="x") == "invalid_account"
    assert refused(books.update_account, b, cash_a, name="Mine now", opening_balance_minor=0, active=True) == "not_found"
    assert refused(service.ledger, b, cash_a, None, None) == "not_found"


def test_sale_dues_ledger_and_voids(two):
    a, _ = two
    cash, sale_id = setup(a)
    row = books.sales(a)[0]
    assert (row["number"], row["received_minor"], row["due_minor"], row["profit_minor"]) == (1, 20_000 * RS, 30_000 * RS, 5_000 * RS)
    assert refused(books.receive, a, ACTOR, sale_id, amount_minor=30_001 * RS, account_id=cash, received_on=TODAY, note=None) == "over_received"
    assert refused(books.update_sale, a, sale_id, sale(sale_minor=10_000 * RS)) == "below_received"
    books.add_money(a, ACTOR, kind="money_out", account_id=cash, amount_minor=100 * RS, entry_date=TODAY, description="Paid consolidator")
    ledger = service.ledger(a, None, None, None)
    assert ledger["closing_minor"] == (1_000 + 20_000 - 500 - 100) * RS == books.accounts(a)[0]["balance_minor"]
    later = service.ledger(a, cash, TODAY + timedelta(days=1), None)
    assert later["entries"] == [] and later["opening_minor"] == ledger["closing_minor"]
    books.receive(a, ACTOR, sale_id, amount_minor=30_000 * RS, account_id=cash, received_on=TODAY, note=None)
    assert books.dues(a) == []
    books.void_sale(a, sale_id, "Entered twice")
    assert books.sales(a) == [] and books.accounts(a)[0]["balance_minor"] == (1_000 - 500 - 100) * RS


def test_the_wallet_is_a_read_only_account_and_never_added_to_own_money(two):
    a, _ = two
    setup(a)
    accounts = service.account_list(a)
    assert accounts[-1]["id"] == service.WALLET_ID and accounts[-1]["read_only"]
    assert service.ledger(a, service.WALLET_ID, None, None)["entries"] == []


def test_exports_in_excel_and_pdf_with_long_names(two):
    a, _ = two
    cash = books.add_account(a, ACTOR, kind="bank", name="B" * 120, opening_balance_minor=0)
    books.add_sale(a, ACTOR, sale(passenger_name="N" * 200), booking_reference=None, received_minor=0, account_id=cash)
    for report in ("ticket-sales", "expenses", "ledger", "customer-dues"):
        title, table = service.table_for(a, report, date(2020, 1, 1), TODAY, None)
        assert service.excel(title, table)[:2] == b"PK"
        assert service.pdf(a, title, table, date(2020, 1, 1), TODAY)[:4] == b"%PDF"


def test_staff_get_only_the_screens_the_owner_switched_on(two, database):
    connection, _, _ = database
    a, _ = two
    staff = "44344344-4443-4443-8443-443443443443"
    connection.execute(sa.text("INSERT INTO users (id, cognito_issuer, cognito_sub, role_id) VALUES (:i, 'https://t.invalid', 'st', 6)"), {"i": staff})
    connection.execute(sa.text("INSERT INTO agency_cognito_assignments (user_id, agency_id, issuer, subject) VALUES (:u, :a, 'https://t.invalid', 'st')"), {"u": staff, "a": a})
    viewer = AgencyViewer(user_id=staff, role="agency_staff", agency_id=a)
    with pytest.raises(HTTPException) as error:
        asyncio.run(routes.require(viewer, "expenses"))
    assert error.value.status_code == 403
    books.set_staff_access(a, ACTOR, staff, {"expenses": True})
    asyncio.run(routes.require(viewer, "expenses"))
    with pytest.raises(HTTPException):
        asyncio.run(routes.require(viewer, "accounts"))
    assert refused(books.set_staff_access, "ag-b", ACTOR, staff, {"accounts": True}) == "not_found"


def test_a_sale_cannot_name_another_agencys_customer(two, database):
    connection, _, _ = database
    a, b = two
    theirs = "55555555-4443-4443-8443-443443443443"
    connection.execute(sa.text("INSERT INTO saved_people (id, owner_agency_id, first_name, last_name) VALUES (:i, :a, 'Sana', 'Raza')"),
                       {"i": theirs, "a": b})
    assert refused(books.add_sale, a, ACTOR, sale(customer_person_id=theirs), booking_reference=None, received_minor=0,
                   account_id=None) == "invalid_customer"
    own = books.add_sale(a, ACTOR, sale(), booking_reference=None, received_minor=0, account_id=None)
    assert refused(books.update_sale, a, own, sale(customer_person_id=theirs)) == "invalid_customer"
