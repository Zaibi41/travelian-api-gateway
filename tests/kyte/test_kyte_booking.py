"""Kyte booking (Book Flights): unpaid and without a PNR; agencies only on live, never on the sandbox. Fake transport only."""

import asyncio
from contextlib import contextmanager
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from app.core.agency_user import AgencyViewer
from app.core.config import settings
from app.core.field_visibility import NONE, BackOfficeUser
from app.schemas.live_flights import HoldRequest
from app.services import flight_holds, kyte_holds, live_flights, suppliers
from app.vendors.flights.kyte import client as kyte
from tests.kyte.test_kyte import ADMIN, EUR, ONE_WAY, STAFF, fake_kyte, setup, southair_off  # noqa: F401 - setup is a fixture

ADULT = {"type": "ADT", "title": "MR", "first_name": "Test", "last_name": "Traveler", "date_of_birth": "1990-01-01", "id_type": "PSPT",
         "document_number": "AB1234567", "document_country": "PAK", "document_expiry": "2031-01-01", "nationality": "PAK"}
#: As read live on the sandbox, 2 December 2026 (easyJet): no PNR, nanosecond time limit.
BOOKED = {"id": "VTI6Qm9va2luZw==", "ticketStatus": "notTicketed", "totalCost": 6123, "currentBalance": 6123, "currency": EUR,
          "acceptedPaymentMethods": ["card"], "ticketTimeLimit": "2026-12-01T20:32:31.392532248Z", "status": "valid"}


@contextmanager
def switched_on(url=kyte.SANDBOX_URL):
    with patch.object(settings, "kyte_booking_enabled", True), patch.object(settings, "kyte_base_url", url):
        yield


def fake(book=None):
    client = fake_kyte(details={"details": {"O1": {"id": "O1", "amount": 6123, "currency": EUR}}})
    client.book = AsyncMock(return_value=BOOKED) if book is None else book if isinstance(book, AsyncMock) else AsyncMock(return_value=book)
    return client


def quote(client, viewer=ADMIN):
    view = asyncio.run(live_flights.search(ONE_WAY, viewer, client_factory=southair_off, kyte_factory=lambda: client))
    fare = next(f for f in view.journeys[0].flights if f.airline_code == "U2").fares[0]
    return fare, asyncio.run(live_flights.reprice(view.search_id, [fare.id], viewer, client_factory=southair_off, kyte_factory=lambda: client))


def hold(client, priced, viewer=ADMIN, total=None):
    request = HoldRequest(quote_id=priced.quote_id, confirmed_total={"amount_minor": total or priced.selling_total.amount_minor, "currency": "EUR"},
                          contact={"first_name": "Test", "last_name": "Customer", "email": "ops@example.invalid", "phone_code": "92", "phone": "3001234567"},
                          passengers=[ADULT])
    save = MagicMock(return_value="TRV-KY1")
    with patch.object(flight_holds.supplier_bookings, "save_hold", save), patch.object(flight_holds, "_save_people", MagicMock(return_value=[])), \
         patch.object(kyte_holds, "logger"), patch.object(flight_holds.notifications, "booking_event", AsyncMock()) as event:
        try:
            return asyncio.run(flight_holds.hold(request, viewer, kyte_factory=lambda: client)), save
        finally:
            assert event.await_count == 0  # a test booking alerts nobody


def test_a_sandbox_booking_is_saved_unpaid_without_a_pnr():
    with switched_on():
        client = fake()
        fare, priced = quote(client)
        assert fare.booking_mode == "hold" and priced.booking_mode == "hold" and priced.booking_enabled is True
        view, save = hold(client, priced)
    assert view.booking_id == "TRV-KY1" and view.pnr is None and kyte_holds.TEST_BOOKING in view.warnings
    offers, passengers = client.book.await_args.args
    assert offers == ["O1"] and client.book.await_count == 1
    assert passengers == [{"id": "1", "type": "adult", "title": "mr", "gender": "male", "firstName": "Test", "lastName": "Traveler",
                           "dateOfBirth": "1990-01-01",
                           "apisData": {"nationality": "PAK", "travelDocType": "passport", "travelDocNumber": "AB1234567", "travelDocExpiry": "2031-01-01"},
                           "contactInformation": {"email": "ops@example.invalid", "phone": [{"countryCode": "92", "number": "3001234567", "type": "Mobile"}]}}]
    assert client.book.await_args.kwargs["transaction_id"] == client.shop.await_args.kwargs["transaction_id"]
    saved = save.call_args.kwargs
    assert (saved["provider"], saved["pnr"], saved["supplier_ref"], saved["supplier_total_minor"]) == ("kyte", None, BOOKED["id"], 6123)
    assert saved["hold_expires_at"].isoformat() == "2026-12-01T20:32:31.392532+00:00" and saved["supplier_response"]["sandbox"] is True
    assert saved["is_test"] is True  # "Do not issue", and no payment is recorded on it


def test_a_test_booking_cant_be_paid_online():
    from datetime import datetime, timedelta, timezone
    now = datetime.now(timezone.utc)
    from app.services import public_booking
    row = {"product": "flight", "booking_status": "held", "payment_status": "unpaid", "issuance_status": "not_issued", "pnr": None,
           "provider_id": "kyte", "hold_expires_at": now + timedelta(days=2)}
    assert public_booking.flight_can_pay(row, now) is False


@pytest.mark.parametrize("url", ["https://api.gokyte.com", "https://api.sandbox.gokyte.com.example.com"])
def test_never_outside_the_sandbox(url):
    with switched_on(url):
        client = fake()
        fare, priced = quote(client)
        assert fare.booking_mode == "request" and priced.booking_enabled is False
        with pytest.raises(flight_holds.HoldError) as error:
            hold(client, priced)
    assert error.value.code == "booking_off" and client.book.await_count == 0


def test_off_by_default_and_never_for_agencies_or_the_website():
    client = fake()
    fare, priced = quote(client)
    assert settings.kyte_booking_enabled is False and fare.booking_mode == "request" and priced.booking_enabled is False
    with switched_on():
        for role in ("agency_owner", "website"):
            with patch.object(settings, "kyte_public_enabled", True), patch.dict(suppliers._settings, {"kyte": {"status": "live"}}):
                view = asyncio.run(live_flights.search(ONE_WAY, BackOfficeUser("a1", role, NONE), client_factory=southair_off,
                                                       kyte_factory=lambda: client))
            assert not any(j.flights for j in view.journeys)  # issue 377: Kyte's fares are in EUR, agencies and the website see Rs only
            with pytest.raises(flight_holds.HoldError):
                hold(client, priced, BackOfficeUser("a1", role, NONE))
        assert client.book.await_count == 0
        with patch.dict(suppliers._settings, {"kyte": {"status": "live"}}):
            assert quote(client, STAFF)[0].booking_mode == "hold"


@pytest.mark.parametrize("book, code", [
    ({**BOOKED, "totalCost": 6124}, "total_unverified"),
    ({**BOOKED, "currency": {"code": "GBP", "decimals": 2}}, "total_unverified"),
    ({**BOOKED, "status": "expired"}, "not_confirmed_hold"),
    ({**BOOKED, "ticketTimeLimit": None}, "not_confirmed_hold"),
    ({"errors": [{"code": "OFFER_EXPIRED"}]}, "hold_refused"),
    (AsyncMock(side_effect=kyte.KyteError("booking_failed", status=400)), "hold_refused"),
    (AsyncMock(side_effect=kyte.KyteError("timeout")), "not_confirmed_hold"),
])
def test_an_unclear_or_different_answer_is_not_saved_or_retried(book, code):
    with switched_on():
        client = fake(book)
        _, priced = quote(client)
        with pytest.raises(flight_holds.HoldError) as error:
            hold(client, priced)
    assert error.value.code == code and client.book.await_count == 1


def test_a_price_not_confirmed_books_nothing():
    with switched_on():
        client = fake()
        _, priced = quote(client)
        with pytest.raises(flight_holds.HoldError):
            hold(client, priced, total=priced.selling_total.amount_minor + 100)
    assert client.book.await_count == 0


def test_live_bookings_are_real_ones():
    with patch.object(settings, "kyte_live_booking_enabled", True), patch.object(settings, "kyte_payment_method", "agencyWallet"), \
         patch.object(settings, "kyte_base_url", "https://api.gokyte.com"):
        client = fake()
        fare, priced = quote(client)
        assert fare.booking_mode == "hold" and priced.booking_enabled is True
        request = HoldRequest(quote_id=priced.quote_id, confirmed_total=priced.selling_total.model_dump(), passengers=[ADULT],
                              contact={"first_name": "Test", "last_name": "Customer", "email": "ops@example.invalid", "phone_code": "92", "phone": "3001234567"})
        save = MagicMock(return_value="TRV-KY2")
        with patch.object(flight_holds.supplier_bookings, "save_hold", save), patch.object(flight_holds, "_save_people", MagicMock(return_value=[])), \
             patch.object(flight_holds.notifications, "booking_event", AsyncMock()) as event:
            view = asyncio.run(flight_holds.hold(request, ADMIN, kyte_factory=lambda: client))
    saved = save.call_args.kwargs
    assert saved["is_test"] is False and saved["supplier_response"]["sandbox"] is False and event.await_count == 1
    assert kyte_holds.TEST_BOOKING not in view.warnings and kyte_holds.NO_PNR_YET in view.warnings


@pytest.mark.parametrize("role", ["agency_owner", "agency_staff"])
def test_agencies_book_live_fares_like_back_office(role):
    """travelian#375: with a real seat to hold, an agency gets Book, not Request to book, and the hold is its own."""
    from app.db import bookings as booking_store

    agency = AgencyViewer("a1", role, NONE, providers=frozenset({"kyte"}), agency_id="agency-1")
    with patch.object(settings, "kyte_live_booking_enabled", True), patch.object(settings, "kyte_payment_method", "agencyWallet"), \
         patch.object(settings, "kyte_base_url", "https://api.gokyte.com"), patch.dict(suppliers._settings, {"kyte": {"status": "live"}}), \
         patch.object(suppliers, "pkr_only", return_value=False):  # the recorded fares are in EUR
        client = fake()
        fare, priced = quote(client, agency)
        assert fare.booking_mode == "hold" and priced.booking_mode == "hold" and priced.booking_enabled is True
        request = HoldRequest(quote_id=priced.quote_id, confirmed_total=priced.selling_total.model_dump(), passengers=[ADULT],
                              contact={"first_name": "Test", "last_name": "Customer", "email": "ops@example.invalid", "phone_code": "92", "phone": "3001234567"})
        save, stamp = MagicMock(return_value="TRV-KY3"), MagicMock()
        with patch.object(flight_holds.supplier_bookings, "save_hold", save), patch.object(flight_holds, "_save_people", MagicMock(return_value=[])), \
             patch.object(booking_store, "stamp_agency", stamp), patch.object(flight_holds.notifications, "booking_event", AsyncMock()):
            view = asyncio.run(flight_holds.hold(request, agency, kyte_factory=lambda: client))
        assert live_flights.can_book(BackOfficeUser("w", "website", NONE), "kyte") is False
    assert view.booking_id == "TRV-KY3" and view.supplier_cost is None and view.profit is None
    stamp.assert_called_once_with("TRV-KY3", "agency-1")
    assert client.book.await_count == 1
