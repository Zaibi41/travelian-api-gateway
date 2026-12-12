"""gateway#97, migration 0050: hotel bookings in Postgres: the USD rate (audited), a stay with its contact and guests, the
one-time claim before booking at RateHawk, the result, the admin detail's hotel stay, and the guest's view."""

import asyncio
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal

from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import text

from app.api.routes import admin_bookings as routes
from app.api.routes import system_settings
from app.core.field_visibility import ALL, NONE, BackOfficeUser, require_back_office, require_super_admin
from app.db import hotel_bookings as store
from app.db.supplier_bookings import CustomerRecord
from tests.database.test_booking_people import ACTOR

CUSTOMER = CustomerRecord("Ali", "Khan", "92", "3001234567", "ali@example.invalid")
STAFF = BackOfficeUser(ACTOR, "staff", NONE)
ADMIN = BackOfficeUser(ACTOR, "super_admin", ALL)


def stay():
    return store.Stay(hotel_name="Hotel A", address="1 Road", city="Dubai", country_code="AE", star_rating=4, check_in=date(2099, 2, 10),
                      check_out=date(2099, 2, 12), nights=2, room_name="Standard Double room", board="Room only", cancellation="free_until",
                      free_cancellation_until=datetime(2099, 2, 9, tzinfo=timezone.utc),
                      rooms=[{"adults": 2, "children_ages": [], "guests": [{"first_name": "Ali", "last_name": "Khan"},
                                                                           {"first_name": "Sara", "last_name": "Khan"}]}],
                      supplier_amount=Decimal("96.00"), supplier_currency="USD", exchange_rate=Decimal("280"))


def user(connection, metadata):
    if not connection.execute(text("SELECT 1 FROM users WHERE id=:id"), {"id": ACTOR}).first():
        connection.execute(metadata.tables["users"].insert().values(id=ACTOR, cognito_issuer="https://t.invalid", cognito_sub="s"))


def create(status="held", channel="staff", expires=None):
    return store.create(status=status, currency="PKR", total_minor=2_688_000, cost_minor=2_688_000, actor_user_id=ACTOR if channel == "staff" else None,
                        channel=channel, customer=CUSTOMER, stay=stay(), book_hash="p-1", hold_expires_at=expires, audit_details={"hotel": "Hotel A"})


def api(viewer):
    app = FastAPI()
    app.include_router(routes.router, prefix="/v1")
    app.include_router(system_settings.router, prefix="/v1")
    app.dependency_overrides[require_back_office] = lambda: viewer
    app.dependency_overrides[require_super_admin] = lambda: viewer
    return TestClient(app)


def test_the_rate_is_saved_once_and_audited(database):
    connection, metadata, _ = database
    user(connection, metadata)
    assert store.usd_to_pkr() is None
    http = api(ADMIN)
    assert http.get("/v1/admin/system/hotel-exchange-rate").json()["usd_to_pkr"] is None
    saved = http.put("/v1/admin/system/hotel-exchange-rate", json={"usd_to_pkr": "280.5"})
    assert saved.status_code == 200 and saved.json()["usd_to_pkr"] == "280.5"
    http.put("/v1/admin/system/hotel-exchange-rate", json={"usd_to_pkr": "280.5"})  # unchanged: not audited again
    assert store.usd_to_pkr() == Decimal("280.5")
    assert connection.scalar(text("SELECT count(*) FROM finance_audit_log WHERE action = 'hotel_exchange_rate_saved'")) == 1
    for bad in ("0", "abc", "5000", "-1"):
        assert http.put("/v1/admin/system/hotel-exchange-rate", json={"usd_to_pkr": bad}).status_code == 422


def test_a_stay_is_saved_claimed_once_and_confirmed(database):
    connection, metadata, _ = database
    user(connection, metadata)
    reference = create()
    stored = store.read(reference)
    assert (stored.product, stored.booking_status, stored.issuance_status, stored.stay.hotel_name, stored.stay.rooms[0]["guests"][1]["first_name"]) == (
        "hotel", "held", "not_issued", "Hotel A", "Sara")
    assert stored.customer.email == "ali@example.invalid" and stored.stay.supplier_amount == Decimal("96.00")
    assert store.claim_booking(reference, reference, ACTOR, ("held",)) is True
    assert store.claim_booking(reference, reference, ACTOR, ("held",)) is False  # once
    assert store.processing_references() == [reference]
    store.set_result(reference, booking_status="confirmed", issuance_status="issued", supplier_status="ok", actor=ACTOR,
                     action="hotel_booking_confirmed", details={}, supplier_order_id="100122607")
    stored = store.read(reference)
    assert (stored.booking_status, stored.issuance_status, stored.supplier_order_id) == ("confirmed", "issued", "100122607")
    actions = list(connection.scalars(text("SELECT action FROM booking_events ORDER BY created_at")))
    assert actions == ["hotel_booking_created", "hotel_booking_started", "hotel_booking_confirmed"]


def test_admin_detail_shows_the_stay_and_cost_only_with_permission(database):
    connection, metadata, _ = database
    user(connection, metadata)
    reference = create()
    detail = api(STAFF).get(f"/v1/admin/bookings/{reference}")
    assert detail.status_code == 200
    body = detail.json()
    assert body["product"] == "hotel"
    hotel = body["hotel_stay"]
    assert (hotel["hotel_name"], hotel["nights"], hotel["state"], hotel["voucher_available"]) == ("Hotel A", 2, "pending_payment", False)
    assert hotel["rooms"][0]["guests"] == [{"first_name": "Ali", "last_name": "Khan"}, {"first_name": "Sara", "last_name": "Khan"}]
    assert "supplier_amount" not in hotel and "book_hash" not in detail.text and "p-1" not in detail.text
    admin = api(ADMIN).get(f"/v1/admin/bookings/{reference}").json()["hotel_stay"]
    assert (admin["supplier_amount"], admin["exchange_rate"]) == ("USD 96.00", "280.0000")
    assert api(STAFF).get(f"/v1/admin/bookings/{reference}/hotel-voucher").status_code == 404  # not confirmed yet


def test_the_guest_sees_the_stay_and_can_pay_only_while_card_booking_is_on(database, monkeypatch):
    from app.core.config import settings
    from app.services import public_booking

    connection, metadata, _ = database
    user(connection, metadata)
    reference = create(status="pending_payment", channel="website", expires=datetime.now(timezone.utc) + timedelta(minutes=30))
    monkeypatch.setattr(public_booking, "card_allowed", lambda provider: True)
    view = asyncio.run(public_booking.booking_view(reference))
    assert (view.product, view.status, view.can_pay, view.hotel.hotel_name, view.travelers) == (
        "hotel", "held", False, "Hotel A", ["Ali Khan", "Sara Khan"])
    monkeypatch.setattr(settings, "public_hotel_booking_enabled", True)
    assert asyncio.run(public_booking.booking_view(reference)).can_pay is True
    store.set_result(reference, booking_status="confirmed", issuance_status="issued", supplier_status="ok", actor=None,
                     action="hotel_booking_confirmed", details={})
    done = asyncio.run(public_booking.booking_view(reference))
    assert (done.status, done.hotel.voucher_available, done.can_pay) == ("issued", True, False)
