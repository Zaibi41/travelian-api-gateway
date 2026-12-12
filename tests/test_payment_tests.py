"""The Rs 10 payment test fare (PAYMENT_TEST_LISTING): Super Admin only, booked as a payment test, never at a supplier."""

import asyncio
from unittest.mock import AsyncMock, patch

from fastapi.testclient import TestClient
from starlette.requests import Request

from app.api.routes import public as public_routes
from app.core.config import settings
from app.core.field_visibility import ALL, BackOfficeUser, super_admin_or_none
from app.db import payment_tests
from app.main import app as main_app
from app.services import public_booking

ADMIN = BackOfficeUser("u-1", "super_admin", ALL)

BOOK = {"ticket_id": payment_tests.LISTING_TICKET_ID, "adults": 1, "fare_terms_acknowledged": True, "payment_method": "card",
        "contact": {"first_name": "Test", "last_name": "Admin", "phone_code": "+92", "phone": "3001234567", "email": "a@example.invalid"},
        "passengers": [{"type": "ADT", "title": "MR", "first_name": "Test", "last_name": "Admin", "date_of_birth": "1990-01-01",
                        "id_type": "PSPT", "document_number": "AB1234567", "document_country": "PAK", "document_expiry": "2030-01-01",
                        "nationality": "PAK", "gender": "M"}]}


def _listing(monkeypatch, *, flag: bool, admin: bool):
    public_booking.SEARCH_LIMIT._hits.clear()
    public_booking.BOOK_LIMIT._hits.clear()
    public_booking._cache = None
    monkeypatch.setattr(settings, "payment_test_listing", flag)
    monkeypatch.setattr(public_routes, "super_admin_or_none", AsyncMock(return_value=ADMIN if admin else None))
    monkeypatch.setattr(public_booking, "fetch_all_group_inventory", AsyncMock(return_value=[]))
    made = []
    monkeypatch.setattr(payment_tests, "create", lambda product, actor, token_hash, contact=None: made.append((product, actor, contact)) or "TRV-T-LIST01")
    monkeypatch.setattr(public_booking, "booking_view", AsyncMock(return_value=public_booking.PublicBookingView(
        reference="TRV-T-LIST01", status="held", payment_status="unpaid", live=True, can_pay=True,
        total=public_booking.PublicMoney(amount_minor=1000, currency="PKR"), paid=public_booking.PublicMoney(amount_minor=0, currency="PKR"))))
    return TestClient(main_app), made


def _test_fares(http, **query):
    data = http.post("/v1/public/group-ticketing/search", json=query).json()["data"]
    return [t for g in data for t in g["tickets"] if t["id"] == payment_tests.LISTING_TICKET_ID]


def test_listing_shows_the_rs10_fare_to_a_super_admin_on_the_searched_route(monkeypatch):
    http, made = _listing(monkeypatch, flag=True, admin=True)
    [fare] = _test_fares(http, origin="ISB", destination="DXB", departure_date="2027-01-05")
    assert fare["selling_price"] == {"amount_minor": 1000, "currency": "PKR"} and fare["remaining"] == 1
    assert fare["sector"] == "ISB - DXB" and fare["departure_date"] == "2027-01-05" and fare["legs"][0]["origin"] == "ISB"
    assert _test_fares(http, origin="ISB", destination="DXB", adults=2) == []  # one adult only

    booked = http.post("/v1/public/group-ticketing/bookings", json=BOOK)
    assert booked.status_code == 201 and booked.json()["reference"] == "TRV-T-LIST01" and booked.json()["access_token"]
    assert made == [("group", "u-1", {"name": "Test Admin"})]  # a payment test booking: no supplier hold
    assert http.post("/v1/public/group-ticketing/bookings", json={**BOOK, "payment_method": "bank_transfer"}).status_code == 409
    assert http.post("/v1/public/group-ticketing/bookings", json={**BOOK, "adults": 2, "passengers": BOOK["passengers"] * 2}).status_code == 409
    assert len(made) == 1


def test_listing_is_hidden_and_unbookable_for_guests_and_when_off(monkeypatch):
    for flag, admin in ((True, False), (False, True), (False, False)):
        http, made = _listing(monkeypatch, flag=flag, admin=admin)
        assert _test_fares(http) == []
        refused = http.post("/v1/public/group-ticketing/bookings", json=BOOK)
        assert refused.status_code == 409 and made == [], (flag, admin)


def test_super_admin_or_none_never_raises():
    def request(headers):
        return Request({"type": "http", "headers": [(k.lower().encode(), v.encode()) for k, v in headers.items()]})

    assert asyncio.run(super_admin_or_none(request({}))) is None
    assert asyncio.run(super_admin_or_none(request({"Authorization": "Basic abc"}))) is None
    with patch.object(settings, "cognito_issuer", None):  # authentication not configured: 503 inside, None outside
        assert asyncio.run(super_admin_or_none(request({"Authorization": "Bearer not-a-jwt"}))) is None
