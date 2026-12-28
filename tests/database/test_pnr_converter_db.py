"""PNR to itinerary (travelian#475) on the real app: who may use it. The text is made up."""

import fitz
import pytest
from fastapi.testclient import TestClient
from sqlalchemy import text

from app.core.authentication import require_authenticated_user
from app.main import app
from app.services import itinerary_pdf
from tests.database.test_agency_access_db import add, member
from tests.database.test_agency_admin_db import person

pytestmark = [pytest.mark.module_access, pytest.mark.agency_access]

BODY = {"text": "2 PK 303 Y 15JAN 5 KHILHE HK1 0800 0945"}


def test_agency_and_staff_may_convert_and_a_customer_may_not(database, monkeypatch):
    connection, _, _ = database
    monkeypatch.setattr(itinerary_pdf, "_airline_logo", lambda *args: None)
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
