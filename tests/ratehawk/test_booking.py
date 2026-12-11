"""Hotel booking (gateway#97): Rs prices from the USD rate, price check, staff booking, website request / card booking,
payment -> booking, RateHawk's booking states and the client's status call. Fake RateHawk and an in-memory store."""

import asyncio
from dataclasses import replace
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
from unittest.mock import AsyncMock, MagicMock, patch

import httpx
import pytest
from pydantic import SecretStr

from app.core.config import settings
from app.core.field_visibility import ALL, NONE, BackOfficeUser
from app.db import hotel_bookings as real_store
from app.schemas.hotels import HotelMoney, HotelSearchRequest
from app.services import hotel_bookings, hotel_search
from app.vendors.hotels.ratehawk.client import RateHawkClient, RateHawkError

from tests.ratehawk import fixtures

ADMIN = BackOfficeUser("u1", "super_admin", ALL)
STAFF = BackOfficeUser("u2", "staff", NONE)
WEBSITE = BackOfficeUser("website", "website", NONE)
CHECK_IN = date.today() + timedelta(days=30)
RATE = Decimal("280")


class FakeStore:
    """The few store calls the service makes, in memory."""

    Stay = real_store.Stay
    StoredStay = real_store.StoredStay

    def __init__(self):
        self.rows: dict[str, dict] = {}
        self.events: list[tuple[str, str]] = []

    def create(self, *, status, currency, total_minor, cost_minor, actor_user_id, channel, customer, stay, book_hash, hold_expires_at,
               audit_details, reference_prefix="TRV-H-", is_test=False, provider="ratehawk"):
        reference = f"{reference_prefix}{len(self.rows) + 1:06d}"
        self.rows[reference] = {"booking_status": status, "payment_status": "unpaid", "issuance_status": "not_issued", "total_minor": total_minor,
                                "currency": currency, "channel": channel, "customer": customer, "stay": stay, "book_hash": book_hash,
                                "partner_order_id": None, "supplier_order_id": None, "supplier_status": None, "cost": cost_minor,
                                "expires": hold_expires_at, "is_test": is_test, "provider": provider}
        return reference

    def read(self, reference):
        row = self.rows.get(reference)
        if row is None:
            return None
        return real_store.StoredStay(booking_id=reference, reference=reference, product="hotel", booking_status=row["booking_status"],
                                     payment_status=row["payment_status"], issuance_status=row["issuance_status"], total_minor=row["total_minor"],
                                     currency=row["currency"], channel=row["channel"], stay=row["stay"], book_hash=row["book_hash"],
                                     partner_order_id=row["partner_order_id"], supplier_order_id=row["supplier_order_id"],
                                     supplier_status=row["supplier_status"], customer=row["customer"], provider=row["provider"])

    def claim_booking(self, reference, partner_order_id, actor, allowed):
        row = self.rows.get(reference)
        if row is None or row["booking_status"] not in allowed or row["issuance_status"] != "not_issued" or row["partner_order_id"]:
            return False
        row.update(issuance_status="processing", partner_order_id=partner_order_id, supplier_status="started")
        return True

    def set_result(self, reference, *, booking_status, issuance_status, supplier_status, actor, action, details, supplier_order_id=None,
                   cost_minor=None):
        row = self.rows[reference]
        if booking_status:
            row["booking_status"] = booking_status
        row.update(issuance_status=issuance_status, supplier_status=supplier_status)
        if supplier_order_id:
            row["supplier_order_id"] = supplier_order_id
        self.events.append((reference, action))


def hp(match="m-96.00", amount="96.00"):
    rate = fixtures.rate(amount)
    rate["match_hash"], rate["book_hash"] = match, "h-1"
    return {"hotels": [{"hid": 101, "rates": [rate]}]}


def prebook(amount="96.00"):
    rate = fixtures.rate(amount)
    rate["book_hash"] = "p-1"
    return {"hotels": [{"hid": 101, "rates": [rate]}], "changes": {"price_changed": amount != "96.00"}}


def fake_client(*, page=None, pre=None, form_amount="96.00", statuses=(("ok", None),), finish_error=None):
    client = MagicMock()
    client.suggest = AsyncMock(return_value=fixtures.suggest())
    client.search_region = AsyncMock(return_value=fixtures.serp())
    client.content_by_ids = AsyncMock(return_value=fixtures.content())
    client.hotel_page = AsyncMock(return_value=page if page is not None else hp())
    client.prebook = AsyncMock(return_value=pre if pre is not None else prebook())
    client.booking_form = AsyncMock(return_value={"order_id": 1, "payment_types": [{"type": "deposit", "amount": form_amount, "currency_code": "USD"}]})
    client.booking_finish = AsyncMock(side_effect=finish_error) if finish_error else AsyncMock(return_value=None)
    client.finish_status = AsyncMock(side_effect=list(statuses))
    client.order_info = AsyncMock(return_value={"order_id": 100122607})
    client.voucher = AsyncMock()
    return client


@pytest.fixture(autouse=True)
def setup():
    hotel_search._sessions.clear()
    hotel_search._content.clear()
    hotel_bookings._quotes.clear()
    store = FakeStore()
    with patch.object(hotel_bookings, "store", store), patch.object(hotel_search, "exchange_rate", AsyncMock(return_value=RATE)), \
         patch.object(settings, "hotel_markup_percent", Decimal("0")), patch.object(settings, "ratehawk_write_enabled", True), \
         patch.object(settings, "ratehawk_endpoint", "https://api-sandbox.example"), \
         patch.object(hotel_bookings.notifications, "booking_event", AsyncMock()), \
         patch.object(hotel_bookings, "INLINE_WAIT_SECONDS", 0.0):
        yield store


def search(viewer, client, rooms=({"adults": 2},)):
    body = HotelSearchRequest(destination="Dubai", check_in=CHECK_IN, check_out=CHECK_IN + timedelta(days=2), rooms=list(rooms))
    return asyncio.run(hotel_search.search(body, viewer, client_factory=lambda: client))


def first_rate(view, price="96.00"):
    hotel = next(h for h in view.hotels if h.name == "Hotel A")
    return next(r for r in hotel.rates if r.total.amount_minor == int(Decimal(price) * RATE) * 100)


def quote_for(viewer, client, rooms=({"adults": 2},)):
    view = search(viewer, client, rooms)
    rate = first_rate(view)
    request = hotel_bookings.HotelPriceCheckRequest(search_id=view.search_id, rate_id=rate.id)
    return asyncio.run(hotel_bookings.price_check(request, viewer, client_factory=lambda: client))


def book_request(quote, guests=(("Ali", "Khan"), ("Sara", "Khan")), total=None):
    return hotel_bookings.HotelBookRequest(
        quote_id=quote.quote_id, confirmed_total=total or quote.total,
        contact={"first_name": "Ali", "last_name": "Khan", "phone_code": "92", "phone": "3001234567", "email": "ali@example.com"},
        rooms=[{"guests": [{"first_name": f, "last_name": l} for f, l in guests]}])


# ---------- prices in Rs ----------

def test_usd_rates_are_sold_in_whole_rupees_with_the_markup():
    with patch.object(settings, "hotel_markup_percent", Decimal("10")):
        priced = hotel_search.price(Decimal("96.00"), "USD", Decimal("280.5"))
    assert (priced.currency, priced.selling_minor, priced.cost_minor) == ("PKR", 2_962_100, 2_692_800)  # 26,928 + 10% = 29,620.8 -> 29,621
    assert hotel_search.price(Decimal("1000"), "PKR", None).selling_minor == 100_000
    assert hotel_search.price(Decimal("96.00"), "USD", None) == hotel_search.Price("USD", 9600, 9600)


def test_search_shows_rupees_with_the_rate_and_marks_usd_rates_unbookable_without_it():
    rate = first_rate(search(ADMIN, fake_client()))
    assert (rate.total.currency, rate.total.amount_minor, rate.bookable) == ("PKR", 2_688_000, True)
    assert rate.supplier_cost.amount_minor == 2_688_000
    with patch.object(hotel_search, "exchange_rate", AsyncMock(return_value=None)):
        view = search(ADMIN, fake_client())
    assert {r.total.currency for h in view.hotels for r in h.rates} == {"USD"} and not any(r.bookable for h in view.hotels for r in h.rates)


# ---------- price check ----------

def test_price_check_finds_the_room_again_and_prebooks_it():
    client = fake_client()
    quote = quote_for(STAFF, client)
    assert client.hotel_page.await_args.kwargs["hid"] == 101 and client.prebook.await_args.args[0] == "h-1"
    assert (quote.total.amount_minor, quote.total.currency, quote.price_changed, quote.booking_enabled) == (2_688_000, "PKR", False, True)
    assert (quote.hotel_name, quote.nights, quote.rooms[0].adults) == ("Hotel A", 2, 2)
    assert quote.supplier_cost is None  # staff without the permission
    stored = hotel_bookings.get_quote(quote.quote_id, STAFF.user_id)
    assert stored.book_hash == "p-1" and hotel_bookings.get_quote(quote.quote_id, ADMIN.user_id) is None


def test_price_check_reports_a_new_price_a_gone_room_and_no_rupee_price():
    assert quote_for(ADMIN, fake_client(pre=prebook("100.00"))).price_changed is True
    with pytest.raises(hotel_bookings.HotelBookingError) as error:
        quote_for(ADMIN, fake_client(page=hp(match="other")))
    assert error.value.code == "rate_gone"
    client = fake_client()
    view = search(ADMIN, client)
    rate = first_rate(view)
    with patch.object(hotel_search, "exchange_rate", AsyncMock(return_value=None)), pytest.raises(hotel_bookings.HotelBookingError) as error:
        asyncio.run(hotel_bookings.price_check(hotel_bookings.HotelPriceCheckRequest(search_id=view.search_id, rate_id=rate.id), ADMIN,
                                               client_factory=lambda: client))
    assert error.value.code == "no_rupee_price" and "Settings" in error.value.message
    client.prebook = AsyncMock(side_effect=RateHawkError("timeout"))
    with pytest.raises(hotel_bookings.HotelBookingError) as error:
        asyncio.run(hotel_bookings.price_check(hotel_bookings.HotelPriceCheckRequest(search_id=view.search_id, rate_id=rate.id), ADMIN,
                                               client_factory=lambda: client))
    assert error.value.status == 502


# ---------- staff booking ----------

def test_staff_booking_is_booked_at_once_with_the_guests_and_a_deposit(setup, request):
    client = fake_client()
    quote = quote_for(STAFF, client, rooms=({"adults": 1, "children_ages": [7]},))
    view = asyncio.run(hotel_bookings.staff_book(book_request(quote), STAFF, client_factory=lambda: client))
    assert view.status == "confirmed"
    row = setup.rows[view.reference]
    assert (row["booking_status"], row["issuance_status"], row["channel"], row["total_minor"], row["is_test"]) == (
        "confirmed", "issued", "staff", 2_688_000, True)
    assert row["supplier_order_id"] == "100122607" and row["stay"].exchange_rate == RATE
    assert client.booking_form.await_args.kwargs["partner_order_id"] == view.reference
    finish = client.booking_finish.await_args.args[0]
    assert finish["rooms"] == [{"guests": [{"first_name": "Ali", "last_name": "Khan"},
                                           {"first_name": "Sara", "last_name": "Khan", "is_child": True, "age": 7}]}]
    assert finish["payment_type"] == {"type": "deposit", "amount": "96.00", "currency_code": "USD"}
    assert finish["user"] == {"email": "ali@example.com", "phone": "+923001234567"}
    assert hotel_bookings.get_quote(quote.quote_id, STAFF.user_id) is None  # a quote books once
    assert request.node.customer_emails == []  # staff confirm their own bookings to the customer


def test_staff_booking_refuses_wrong_guests_a_changed_total_and_booking_off():
    client = fake_client()
    quote = quote_for(STAFF, client)
    for request, code in ((book_request(quote, guests=(("Ali", "Khan"),)), "guests_mismatch"),
                          (book_request(quote, total=HotelMoney(amount_minor=1, currency="PKR")), "price_changed")):
        with pytest.raises(hotel_bookings.HotelBookingError) as error:
            asyncio.run(hotel_bookings.staff_book(request, STAFF, client_factory=lambda: client))
        assert error.value.code == code
    with patch.object(settings, "ratehawk_write_enabled", False), pytest.raises(hotel_bookings.HotelBookingError) as error:
        asyncio.run(hotel_bookings.staff_book(book_request(quote), STAFF, client_factory=lambda: client))
    assert error.value.code == "booking_off"
    client.booking_form.assert_not_awaited()


def test_a_higher_price_at_booking_or_a_refusal_books_nothing(setup):
    client = fake_client(form_amount="120.00")
    view = asyncio.run(hotel_bookings.staff_book(book_request(quote_for(STAFF, client)), STAFF, client_factory=lambda: client))
    assert view.status == "failed" and setup.rows[view.reference]["booking_status"] == "cancelled"
    client.booking_finish.assert_not_awaited()

    client = fake_client(statuses=(("error", "soldout"),))
    view = asyncio.run(hotel_bookings.staff_book(book_request(quote_for(STAFF, client)), STAFF, client_factory=lambda: client))
    assert view.status == "failed" and setup.rows[view.reference]["supplier_status"] == "error:soldout"


def test_a_slow_confirmation_is_processing_then_checked_again(setup):
    client = fake_client(statuses=(("processing", None), ("error", "timeout"), ("ok", None)))

    async def flow():
        with patch.object(hotel_bookings, "BACKGROUND_CHECKS", (0.0, 0.0)):
            view = await hotel_bookings.staff_book(book_request(quote_for_async_ready), STAFF, client_factory=lambda: client)
            assert view.status == "processing"
            assert setup.rows[view.reference]["issuance_status"] == "processing"
            await asyncio.sleep(0.05)
            return view

    quote_for_async_ready = quote_for(STAFF, client)
    view = asyncio.run(flow())
    assert setup.rows[view.reference]["booking_status"] == "confirmed"
    assert hotel_bookings._view_status(setup.read(view.reference)) == "confirmed"


def test_a_finish_call_that_may_have_reached_ratehawk_is_checked_not_assumed(setup):
    client = fake_client(finish_error=RateHawkError("timeout"), statuses=(("ok", None),))

    async def flow():
        with patch.object(hotel_bookings, "BACKGROUND_CHECKS", (0.0,)):
            view = await hotel_bookings.staff_book(book_request(quote), STAFF, client_factory=lambda: client)
            assert view.status == "processing" and setup.rows[view.reference]["issuance_status"] == "unknown"
            await asyncio.sleep(0.05)
            return view

    quote = quote_for(STAFF, client)
    view = asyncio.run(flow())
    assert setup.rows[view.reference]["booking_status"] == "confirmed"


def test_staff_check_status_finishes_a_processing_booking(setup):
    client = fake_client(statuses=(("processing", None),))
    quote = quote_for(STAFF, client)

    async def first():
        with patch.object(hotel_bookings, "_watch", lambda *a: None):
            return await hotel_bookings.staff_book(book_request(quote), STAFF, client_factory=lambda: client)

    view = asyncio.run(first())
    client.finish_status = AsyncMock(return_value=("ok", None))
    checked = asyncio.run(hotel_bookings.check_status(view.reference, "u2", client_factory=lambda: client))
    assert checked.status == "confirmed"


# ---------- website ----------

def test_website_booking_is_a_request_while_card_booking_is_off(setup, request):
    client = fake_client()
    quote = quote_for(WEBSITE, client)
    assert quote.booking_enabled is True and quote.supplier_cost is None
    reference, status = asyncio.run(hotel_bookings.website_book(book_request(quote), WEBSITE, card_allowed=True))
    assert status == "requested" and reference.startswith("TRV-R-") and setup.rows[reference]["expires"] is None
    hotel_bookings.notifications.booking_event.assert_awaited()
    assert hotel_bookings.notifications.booking_event.await_args.args[0] == "booking_requested"
    client.booking_form.assert_not_awaited()
    assert request.node.customer_emails == [(reference, "hotel_request_received", "card")]


def test_website_card_booking_waits_for_payment_then_books(setup, request):
    client = fake_client()
    quote = quote_for(WEBSITE, client)
    with patch.object(settings, "public_hotel_booking_enabled", True):
        reference, status = asyncio.run(hotel_bookings.website_book(book_request(quote), WEBSITE, card_allowed=True))
    assert status == "pending_payment" and setup.rows[reference]["expires"] > datetime.now(timezone.utc)
    client.booking_form.assert_not_awaited()

    async def paid():
        with patch.object(hotel_bookings, "configured_client", lambda: client):
            hotel_bookings.start_after_verified_card_payment(reference)
            await asyncio.sleep(0.05)

    asyncio.run(paid())
    assert (setup.rows[reference]["booking_status"], setup.rows[reference]["issuance_status"]) == ("confirmed", "issued")
    assert [kind for _, kind, _ in request.node.customer_emails] == ["hotel_payment_received", "hotel_confirmed"]  # none while unpaid
    # a repeat payment result books nothing twice
    asyncio.run(paid())
    assert client.booking_form.await_count == 1


def test_a_paid_website_booking_the_hotel_refuses_alerts_staff(setup, request):
    client = fake_client(statuses=(("error", "soldout"),))
    quote = quote_for(WEBSITE, client)
    with patch.object(settings, "public_hotel_booking_enabled", True):
        reference, _ = asyncio.run(hotel_bookings.website_book(book_request(quote), WEBSITE, card_allowed=True))

    async def paid():
        with patch.object(hotel_bookings, "configured_client", lambda: client):
            hotel_bookings.start_after_verified_card_payment(reference)
            await asyncio.sleep(0.05)

    asyncio.run(paid())
    assert setup.rows[reference]["booking_status"] == "paid_not_ticketed"
    assert hotel_bookings.notifications.booking_event.await_args.args[0] == "paid_not_issued"
    assert [kind for _, kind, _ in request.node.customer_emails] == ["hotel_payment_received", "hotel_not_confirmed"]


def test_rupee_only_filter_for_the_website():
    from app.api.routes.public import _rupee_only

    with patch.object(hotel_search, "exchange_rate", AsyncMock(return_value=None)):
        view = search(WEBSITE, fake_client())
    assert _rupee_only(view).hotels == []
    assert _rupee_only(search(WEBSITE, fake_client())).hotels


# ---------- client ----------

def test_client_reads_ratehawks_booking_states():
    answers = iter([httpx.Response(200, json={"status": "ok", "data": {}}), httpx.Response(200, json={"status": "processing", "data": {}}),
                    httpx.Response(200, json={"status": "error", "error": "soldout", "data": None}), httpx.Response(502, text="bad gateway")])
    client = RateHawkClient("https://api.example", "1", SecretStr("k"), transport=httpx.MockTransport(lambda r: next(answers)))
    assert [asyncio.run(client.finish_status("TRV-H-1")) for _ in range(4)] == [("ok", None), ("processing", None), ("error", "soldout"),
                                                                                  ("error", "unknown")]


def test_booking_calls_are_refused_while_writes_are_off():
    from app.vendors.hotels.ratehawk.client import RateHawkWritesDisabled

    client = RateHawkClient("https://api.example", "1", SecretStr("k"), writes_enabled=False,
                            transport=httpx.MockTransport(lambda r: httpx.Response(200, json={"status": "ok", "data": {}})))
    with pytest.raises(RateHawkWritesDisabled):
        asyncio.run(client.booking_form(partner_order_id="x", book_hash="h", language="en", user_ip="127.0.0.1"))
