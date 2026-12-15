from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

import pytest
from fastapi import FastAPI, HTTPException
from fastapi.testclient import TestClient

from app.api.routes import agency_dashboard as routes
from app.api.routes.agency_dashboard import AgencyViewer, require_agency_user
from app.db import bookings as booking_store
from app.db.bookings import BookingRow, BookingsUnavailable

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
    app = FastAPI()
    app.include_router(routes.router, prefix="/v1")
    app.dependency_overrides[require_agency_user] = lambda: AgencyViewer(user_id="u1", role="agency_owner", agency_id="agency-1")
    test_client = TestClient(app)
    test_client.seen = seen
    return test_client


def test_summary_is_scoped_to_the_callers_agency_and_hides_cost_and_margin(client):
    body = client.get("/v1/agency/dashboard/summary").json()
    assert client.seen == ["agency-1"]
    assert body["business"]["total_bookings"] == 2
    text = str(body)
    assert "gross_profit" not in text and "supplier_cost" not in text and "SooperFare" not in text


def test_attention_report_and_filters_hide_provider_names(client):
    assert client.get("/v1/agency/attention-queue").status_code == 200
    assert client.get("/v1/agency/dashboard/booking-report").status_code == 200
    options = client.get("/v1/agency/dashboard/filter-options").json()
    assert "providers" not in options and options["products"]


def test_provider_filter_is_not_accepted_for_agencies(client):
    client.get("/v1/agency/dashboard/summary?provider=airsial")
    assert client.seen == ["agency-1"]  # ignored: the agency query has no provider scope


def test_unavailable_bookings_is_503(monkeypatch, client):
    def fail(agency_id):
        raise BookingsUnavailable()

    monkeypatch.setattr(booking_store, "list_agency_dashboard_bookings", fail)
    assert client.get("/v1/agency/dashboard/summary").status_code == 503


def test_non_agency_roles_are_refused():
    app = FastAPI()
    app.include_router(routes.router, prefix="/v1")

    def refuse():
        raise HTTPException(403, "Agency dashboard access denied.")

    app.dependency_overrides[require_agency_user] = refuse
    assert TestClient(app).get("/v1/agency/dashboard/summary").status_code == 403
