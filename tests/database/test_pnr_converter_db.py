"""PNR to itinerary (travelian#475) on the real app: who may use it. The text is made up."""

import fitz
import pytest
from fastapi.testclient import TestClient
from sqlalchemy import text

from app.services import airline_logos
from app.core.authentication import require_authenticated_user
from app.main import app
from app.services import itinerary_pdf
from tests.database.test_agency_access_db import add, member
from tests.database.test_agency_admin_db import person

pytestmark = [pytest.mark.module_access, pytest.mark.agency_access]

BODY = {"text": "2 PK 303 Y 15JAN 5 KHILHE HK1 0800 0945"}


def test_agency_and_staff_may_convert_and_a_customer_may_not(database, monkeypatch):
    connection, _, _ = database
    monkeypatch.setattr(airline_logos, "logo_for", lambda code, name=None: (code, None))
    admin, _ = person(connection, "pnr-admin", 5)
    app.dependency_overrides[require_authenticated_user] = lambda: admin
    try:
        http = TestClient(app)
        agency = add(http, "Sample Agency One")
        roles = connection.execute(text("SELECT name, id FROM roles")).all()
        ids = dict((name, number) for name, number in roles)
        for role, expected in (("agency_owner", 200), ("agency_staff", 200), ("customer", 403)):
            identity = (member(connection, agency, f"pnr-{role}", ids[role]) if role != "customer"
                        else person(connection, "pnr-customer", ids[role])[0])
            app.dependency_overrides[require_authenticated_user] = lambda: identity
            assert http.post("/v1/agent-tools/pnr/convert", json=BODY).status_code == expected, role
            answer = http.post("/v1/agent-tools/pnr/itinerary", json=BODY)
            assert answer.status_code == expected, role
            if expected == 200:
                printed = "".join(page.get_text() for page in fitz.open(stream=answer.content))
                assert "Sample Agency One" in printed and "Travelian" not in printed
        staff, _ = person(connection, "pnr-staff", ids["staff"])
        app.dependency_overrides[require_authenticated_user] = lambda: staff
        assert http.post("/v1/agent-tools/pnr/convert", json=BODY).status_code == 200
    finally:
        app.dependency_overrides.pop(require_authenticated_user, None)


INVOICE = {**BODY, "invoice_number": "INV-000001", "bill_to_name": "Sample Payer", "bill_to_details": "Sample Road, Lahore",
           "lines": [{"description": "Ticket", "amount_minor": 5_000_000}, {"description": "Service", "amount_minor": 100_000}],
           "discount_minor": 100_000, "amount_due_minor": 2_000_000}


def test_invoice_carries_the_issuers_letterhead_and_records_nothing(database, monkeypatch):
    connection, _, _ = database
    monkeypatch.setattr(airline_logos, "logo_for", lambda code, name=None: (code, None))
    admin, _ = person(connection, "inv-admin", 5)
    app.dependency_overrides[require_authenticated_user] = lambda: admin
    try:
        http = TestClient(app)
        connection.execute(text("INSERT INTO payment_accounts (id, method, label, bank_name, account_title, iban)"
                                " VALUES ('acc-inv', 'bank_transfer', 'Synthetic', 'Synthetic Bank', 'Synthetic Title',"
                                " 'PK36SCBL0000001123456702')"))
        agency = add(http, "Sample Agency One")
        ids = dict((name, number) for name, number in connection.execute(text("SELECT name, id FROM roles")).all())
        books = ("booking_payments", "agency_books_sales", "agency_books_entries")
        counts = lambda: [connection.execute(text(f"SELECT count(*) FROM {name}")).scalar() for name in books]  # noqa: E731
        before = counts()

        def printed(identity, **changes):
            app.dependency_overrides[require_authenticated_user] = lambda: identity
            answer = http.post("/v1/agent-tools/pnr/invoice", json={**INVOICE, **changes})
            assert answer.status_code == 200, answer.text
            assert answer.headers["cache-control"] == "private, no-store"
            return " ".join("".join(page.get_text() for page in fitz.open(stream=answer.content)).split())

        def number(identity):
            app.dependency_overrides[require_authenticated_user] = lambda: identity
            return http.post("/v1/agent-tools/pnr/invoice-number").json()["invoice_number"]

        owner = member(connection, agency, "inv-owner", ids["agency_owner"])
        theirs = printed(owner)
        assert "Sample Agency One" in theirs and "Travelian" not in theirs and "Synthetic Bank" not in theirs
        for expected in ("INV-000001", "Sample Payer", "Sample Road, Lahore", "PKR 51,000", "PKR 1,000", "PKR 50,000", "PKR 20,000"):
            assert expected in theirs, expected
        ours = printed(admin)
        assert "Synthetic Bank" in ours and "PK36SCBL0000001123456702" in ours
        assert [number(owner), number(owner), number(admin)] == ["INV-000001", "INV-000002", "INV-000001"]
        assert counts() == before
        app.dependency_overrides[require_authenticated_user] = lambda: admin
        for bad in ({"discount_minor": 9_000_000}, {"amount_due_minor": 9_000_000}, {"lines": []}, {"bill_to_name": "  "}):
            assert http.post("/v1/agent-tools/pnr/invoice", json={**INVOICE, **bad}).status_code == 422, bad
        customer, _ = person(connection, "inv-customer", ids["customer"])
        app.dependency_overrides[require_authenticated_user] = lambda: customer
        assert http.post("/v1/agent-tools/pnr/invoice", json=INVOICE).status_code == 403
        assert http.post("/v1/agent-tools/pnr/invoice-number").status_code == 403
    finally:
        app.dependency_overrides.pop(require_authenticated_user, None)
