from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.api.routes import agency_bookings as routes
from app.api.routes.agency_dashboard import AgencyViewer, require_agency_user
from app.db import bookings as booking_store
from app.db.bookings import BookingRow

PKT = ZoneInfo("Asia/Karachi")


def row(n, **overrides):
    values = dict(
        booking_id=f"B{n}", pnr=f"PNR{n}", product="flight", provider="SooperFare", status="ticket_issued",
        payment_status="paid", ticket_status="issued", created_at=datetime.now(PKT) - timedelta(hours=1),
        hold_expires_at=None, currency="PKR", total_minor=1_000_000, supplier_cost_minor=900_000,
    )
    values.update(overrides)
    return BookingRow(**values)


@pytest.fixture
def client(monkeypatch):
    seen = []
    monkeypatch.setattr(booking_store, "list_agency_dashboard_bookings", lambda agency_id: seen.append(agency_id) or [row(1), row(2)])
    monkeypatch.setattr(routes.booking_people, "read", lambda booking_id: None)
    app = FastAPI()
    app.include_router(routes.router, prefix="/v1")
    app.dependency_overrides[require_agency_user] = lambda: AgencyViewer(user_id="u1", role="agency_owner", agency_id="agency-1")
    test_client = TestClient(app)
    test_client.seen = seen
    return test_client


def test_list_is_scoped_and_hides_supplier_fields(client):
    body = client.get("/v1/agency/bookings")
    assert body.status_code == 200 and client.seen == ["agency-1"]
    text = str(body.json())
    assert "SooperFare" not in text and "supplier_cost" not in text and "margin" not in text.lower()


def test_search_by_pnr(client):
    results = client.get("/v1/agency/bookings?q=pnr2").json()
    assert results["total"] == 1
    assert [r["booking_id"] for r in results["items"]] == ["B2"]


def test_detail_has_no_actions_or_supplier_data(client):
    response = client.get("/v1/agency/bookings/B1")
    assert response.status_code == 200
    text = str(response.json())
    assert "SooperFare" not in text and "supplier_cost" not in text
    assert client.get("/v1/agency/bookings/NOPE").status_code == 404


def test_detail_hides_staff_audit_payments_and_email_problems(client, monkeypatch):
    from app.db.booking_people import AuditEvent, People

    events = [AuditEvent("hold_created", "staff-user-9", datetime.now(PKT), {"supplier_pnr": "SUP999", "note": "internal"}, "staff"),
              AuditEvent("customer_email_bounced", "staff-user-9", datetime.now(PKT), {"email": "x@example.invalid"}, "staff")]
    monkeypatch.setattr(routes.booking_people, "read", lambda booking_id: People(None, [], events))
    body = client.get("/v1/agency/bookings/B1").json()
    text = str(body)
    assert "audit" not in body and "customer_email_problems" not in body and "payments" not in body
    assert "staff-user-9" not in text and "SUP999" not in text


def test_detail_only_has_allowlisted_fields(client):
    from app.api.routes.agency_bookings import AGENCY_DETAIL_FIELDS

    body = client.get("/v1/agency/bookings/B1").json()
    assert set(body) <= set(AGENCY_DETAIL_FIELDS)
    for hidden in ("provider", "supplier_payment", "audit", "payments", "chosen_account", "payment_slips", "payment_shortfall",
                   "sold_through", "customer_email_problems", "supplier_booking", "hotel_stay", "can_record_payments", "can_issue_tickets"):
        assert hidden not in body


def test_the_customer_is_named_not_the_agency_itself(client, monkeypatch):
    rows = [row(1, agency_name="My Agency", customer_name="Test Traveler"), row(2, agency_name="My Agency")]
    monkeypatch.setattr(booking_store, "list_agency_dashboard_bookings", lambda agency_id: rows)
    names = {item["booking_id"]: item["customer_or_agency"] for item in client.get("/v1/agency/bookings").json()["items"]}
    assert names == {"B1": "Test Traveler", "B2": "My Agency"}
    assert client.get("/v1/agency/bookings/B1").json()["customer_or_agency"] == "Test Traveler"
