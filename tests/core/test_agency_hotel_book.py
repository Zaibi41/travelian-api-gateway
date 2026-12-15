import asyncio
from unittest.mock import patch

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.api.routes import hotels as routes
from app.core.agency_user import AgencyViewer, require_booking_user
from app.core.field_visibility import NONE, BackOfficeUser
from app.db import agency_wallets
from app.services import hotel_bookings

BODY = {"quote_id": "q" * 20, "confirmed_total": {"amount_minor": 100_000, "currency": "PKR"}, "rooms": [{"guests": [{"first_name": "Ali", "last_name": "Khan"}]}],
        "contact": {"first_name": "A", "last_name": "B", "phone_code": "92", "phone": "3001234567", "email": "a@b.pk"}}


def client(viewer):
    app = FastAPI()
    app.include_router(routes.router, prefix="/v1")
    app.dependency_overrides[require_booking_user] = lambda: viewer
    return TestClient(app)


def test_agency_bookings_go_through_the_wallet_path_and_back_office_keeps_its_own():
    agency = AgencyViewer("u1", "agency_owner", NONE, frozenset(), agency_id="ag-1")
    calls = []

    async def agency_book(request, viewer):
        calls.append("agency")
        return hotel_bookings.HotelBookingView(reference="TRV-H-1", status="confirmed", message="ok")

    async def staff_book(request, viewer):
        calls.append("staff")
        return hotel_bookings.HotelBookingView(reference="TRV-H-2", status="confirmed", message="ok")

    with patch.object(hotel_bookings, "agency_book", agency_book), patch.object(hotel_bookings, "staff_book", staff_book):
        client(agency).post("/v1/hotels/bookings", json=BODY)
        client(BackOfficeUser("s1", "staff", NONE)).post("/v1/hotels/bookings", json=BODY)
    assert calls == ["agency", "staff"]


def test_an_agency_with_too_little_in_the_wallet_books_nothing(monkeypatch):
    class Price: selling_minor, cost_minor = 100_000, 80_000
    class Quote: supplier = "ratehawk"; price = Price()

    monkeypatch.setattr(hotel_bookings, "_checked", lambda request, viewer: Quote())
    monkeypatch.setattr(hotel_bookings, "writes_enabled", lambda supplier: True)
    monkeypatch.setattr(agency_wallets, "agency_statement", lambda agency_id: (99_999, []))
    created = []
    monkeypatch.setattr(hotel_bookings.store, "create", lambda **kw: created.append(kw))
    request = hotel_bookings.HotelBookRequest.model_validate(BODY)
    with pytest.raises(hotel_bookings.HotelBookingError) as refused:
        asyncio.run(hotel_bookings.agency_book(request, AgencyViewer("u1", "agency_owner", NONE, frozenset(), agency_id="ag-1")))
    assert refused.value.code == "insufficient_wallet" and refused.value.status == 409 and created == []
