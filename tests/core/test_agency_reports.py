from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.api.routes import agency_reports as routes
from app.api.routes.agency_dashboard import AgencyViewer, require_agency_user
from app.db import bookings as booking_store
from tests.core.test_agency_bookings import row

PKT = ZoneInfo("Asia/Karachi")
DAY = datetime(2026, 12, 10, 12, tzinfo=PKT)


def client(monkeypatch, rows):
    monkeypatch.setattr(booking_store, "list_agency_dashboard_bookings", lambda agency_id: rows)
    app = FastAPI()
    app.include_router(routes.router, prefix="/v1")
    app.dependency_overrides[require_agency_user] = lambda: AgencyViewer(user_id="u1", role="agency_staff", agency_id="ag-1")
    return TestClient(app)


def test_sales_by_day_and_product_without_cost_or_profit(monkeypatch):
    rows = [row(1, created_at=DAY, total_minor=100_000), row(2, created_at=DAY, total_minor=50_000),
            row(3, created_at=DAY, status="cancelled", total_minor=70_000), row(4, created_at=DAY - timedelta(days=30), total_minor=9),
            row(5, created_at=DAY, product="hotel", total_minor=20_000)]
    body = client(monkeypatch, rows).get("/v1/agency/reports/sales", params={"date_from": "2026-12-01", "date_to": "2026-12-31"}).json()
    assert body["bookings"] == 3 and body["sold_minor"] == 170_000 and body["cancelled"] == 1
    assert {(r["product"], r["bookings"], r["sold_minor"]) for r in body["rows"]} == {("flight", 2, 150_000), ("hotel", 1, 20_000)}
    text = str(body).lower()
    assert "cost" not in text and "profit" not in text and "margin" not in text and "sooperfare" not in text


def test_product_filter_and_bad_ranges(monkeypatch):
    api = client(monkeypatch, [row(1, created_at=DAY), row(2, created_at=DAY, product="hotel")])
    only = api.get("/v1/agency/reports/sales", params={"date_from": "2026-12-01", "date_to": "2026-12-31", "product": "hotel"}).json()
    assert only["bookings"] == 1
    assert api.get("/v1/agency/reports/sales", params={"date_from": "2026-12-31", "date_to": "2026-12-01"}).status_code == 422
    assert api.get("/v1/agency/reports/sales", params={"date_from": "2025-01-01", "date_to": "2026-12-31"}).status_code == 422
