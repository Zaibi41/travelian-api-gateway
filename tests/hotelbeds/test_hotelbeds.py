"""Hotelbeds: signature, normaliser, search next to RateHawk, price check, booking, status check, voucher and the
Super Admin cancel. A fake Hotelbeds over httpx.MockTransport; an in-memory store. Answer shapes follow Hotelbeds'
APItude documentation examples."""

import asyncio
import hashlib
import json
from datetime import date, datetime, timedelta
from decimal import Decimal
from unittest.mock import AsyncMock, patch

import httpx
import pytest
from pydantic import SecretStr

from app.core.config import settings
from app.core.field_visibility import ALL, NONE, BackOfficeUser
from app.schemas.hotels import HotelSearchRequest
from app.services import hotel_bookings, hotel_search, hotelbeds_hotels
from app.vendors.hotels.hotelbeds import normalize
from app.vendors.hotels.hotelbeds.client import HotelbedsClient, HotelbedsError, HotelbedsNotConfigured, signature
from app.vendors.hotels.ratehawk.client import RateHawkNotConfigured

from tests.ratehawk.test_booking import FakeStore, book_request

ADMIN = BackOfficeUser("u1", "super_admin", ALL)
STAFF = BackOfficeUser("u2", "staff", NONE)
CHECK_IN = date.today() + timedelta(days=30)
CHECK_OUT = CHECK_IN + timedelta(days=2)
RATE = Decimal("280")


def hb_rate(key="K1", net="100.00", rate_type="BOOKABLE", **extra):
    return {"rateKey": key, "rateClass": "NOR", "rateType": rate_type, "net": net, "allotment": 3, "paymentType": "AT_WEB",
            "packaging": False, "boardCode": "BB", "boardName": "BED AND BREAKFAST",
            "cancellationPolicies": [{"amount": net, "from": f"{(CHECK_IN - timedelta(days=3)).isoformat()}T23:59:00+04:00"}],
            "rooms": 1, "adults": 2, "children": 0, "rateCommentsId": "102|166598|0", **extra}


def availability(rates=None, currency="USD"):
    return {"hotels": {"hotels": [{"code": 3424, "name": "Desert Rose Hotel", "categoryCode": "4EST", "categoryName": "4 STARS",
                                   "destinationCode": "DXB", "destinationName": "Dubai", "currency": currency,
                                   "rooms": [{"code": "DBL.ST", "name": "DOUBLE STANDARD", "rates": rates or [hb_rate()]}]}],
                       "total": 1}}


CONTENT = {"hotels": [{"code": 3424, "name": {"content": "Desert Rose Hotel"}, "countryCode": "AE", "city": {"content": "DUBAI"},
                       "address": {"content": "Sheikh Zayed Road 1"}, "postalCode": "00000", "categoryCode": "4EST",
                       "phones": [{"phoneNumber": "+97140000000", "phoneType": "PHONEBOOKING"}],
                       "images": [{"imageTypeCode": "HAB", "path": "00/003424/room.jpg", "visualOrder": 1},
                                  {"imageTypeCode": "GEN", "path": "00/003424/main.jpg", "visualOrder": 2},
                                  {"imageTypeCode": "GEN", "path": "../evil.jpg", "visualOrder": 3}]}]}
DESTINATIONS = {"destinations": [{"code": "DXB", "name": {"content": "Dubai"}, "countryCode": "AE"},
                                 {"code": "DXX", "name": {"content": "Dubai Marina Area"}, "countryCode": "AE"},
                                 {"code": "MKX", "name": {"content": "Makkah"}, "countryCode": "SA"}], "total": 3}


class FakeHotelbeds:
    def __init__(self, *, avail=None, check=None, book=None, book_error=None, detail=None, listing=None, cancel=None):
        self.calls: list[tuple[str, str, dict, dict | None]] = []
        self.avail, self.check, self.book, self.book_error = avail or availability(), check, book, book_error
        self.detail, self.listing, self.cancel = detail, listing, cancel

    def handler(self, request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content) if request.content else None
        path = request.url.path
        self.calls.append((request.method, path, dict(request.url.params), body))
        assert request.headers["Api-key"] == "key" and request.headers["Accept-Encoding"] == "gzip"
        if path.endswith("/locations/destinations"):
            return httpx.Response(200, json=DESTINATIONS)
        if path.endswith("/hotel-content-api/1.0/hotels"):
            return httpx.Response(200, json=CONTENT)
        if path.endswith("/types/ratecommentdetails"):
            return httpx.Response(200, json={"code": "102|166598|0", "commentsByRates": [{"comments": [{"description": "Tourism fee payable at the hotel."}]}]})
        if path.endswith("/hotel-api/1.0/hotels"):
            return httpx.Response(200, json=self.avail)
        if path.endswith("/checkrates"):
            return httpx.Response(200, json=self.check)
        if path.endswith("/hotel-api/1.0/bookings") and request.method == "POST":
            if self.book_error:
                raise self.book_error
            return httpx.Response(200, json=self.book)
        if path.endswith("/hotel-api/1.0/bookings") and request.method == "GET":
            return httpx.Response(200, json=self.listing)
        if "/bookings/" in path and request.method == "GET":
            return httpx.Response(200, json=self.detail)
        if "/bookings/" in path and request.method == "DELETE":
            return httpx.Response(200, json=self.cancel)
        return httpx.Response(404, json={"error": {"code": "NOT_FOUND", "message": "no"}})

    def client(self, writes=True):
        return HotelbedsClient("https://hb.example", SecretStr("key"), SecretStr("secret"), writes_enabled=writes,
                               transport=httpx.MockTransport(self.handler))

    def paths(self):
        return [(method, path.split("/1.0", 1)[1]) for method, path, _, _ in self.calls]


def no_ratehawk():
    raise RateHawkNotConfigured()


@pytest.fixture(autouse=True)
def setup():
    hotel_search._sessions.clear()
    hotel_bookings._quotes.clear()
    hotelbeds_hotels.forget()
    store = FakeStore()
    with patch.object(hotel_bookings, "store", store), patch.object(hotel_search, "exchange_rate", AsyncMock(return_value=RATE)), \
         patch.object(settings, "hotel_markup_percent", Decimal("0")), patch.object(settings, "hotelbeds_write_enabled", True), \
         patch.object(settings, "hotelbeds_endpoint", "https://api.test.hotelbeds.com"), \
         patch.object(hotel_bookings.notifications, "booking_event", AsyncMock()):
        yield store


def run_search(fake, viewer=ADMIN, rooms=({"adults": 2},), destination="Dubai", kind=None):
    body = HotelSearchRequest(destination=destination, destination_kind=kind, check_in=CHECK_IN, check_out=CHECK_OUT, rooms=list(rooms))
    return asyncio.run(hotel_search.search(body, viewer, client_factory=no_ratehawk, hotelbeds_factory=fake.client))


def quote(fake, viewer=STAFF):
    view = run_search(fake, viewer)
    rate = view.hotels[0].rates[0]
    request = hotel_bookings.HotelPriceCheckRequest(search_id=view.search_id, rate_id=rate.id)
    return asyncio.run(hotel_bookings.price_check(request, viewer, client_factory=fake.client))


# ---------- client ----------

def test_signature_is_sha256_of_key_secret_and_unix_seconds():
    assert signature("k", "s", 1_700_000_000.9) == hashlib.sha256(b"ks1700000000").hexdigest()


def test_client_needs_host_key_and_secret_and_reads_errors():
    with pytest.raises(HotelbedsNotConfigured):
        HotelbedsClient("https://hb.example", SecretStr("key"), None)
    client = HotelbedsClient("https://hb.example", SecretStr("key"), SecretStr("s"), transport=httpx.MockTransport(
        lambda request: httpx.Response(400, json={"error": {"code": "INVALID_REQUEST", "message": "bad stay"}})))
    with pytest.raises(HotelbedsError) as error:
        asyncio.run(client.status())
    assert (error.value.error_code, error.value.status) == ("INVALID_REQUEST", 400)


def test_booking_and_cancelling_need_the_write_switch():
    fake = FakeHotelbeds()
    with pytest.raises(HotelbedsError) as error:
        asyncio.run(fake.client(writes=False).book({}))
    assert error.value.error_code == "writes_disabled" and fake.calls == []
    with pytest.raises(HotelbedsError):
        asyncio.run(fake.client(writes=False).cancel("1-1", simulate=False, language="ENG"))
    fake.cancel = {"booking": {"status": "CONFIRMED"}}
    asyncio.run(fake.client(writes=False).cancel("1-1", simulate=True, language="ENG"))  # a simulation changes nothing
    assert fake.calls[-1][2]["cancellationFlag"] == "SIMULATION"


# ---------- normaliser ----------

def test_only_sellable_rates_for_the_whole_occupancy_are_kept():
    rates = [hb_rate("ok"), hb_rate("hotel", paymentType="AT_HOTEL"), hb_rate("pkg", packaging=True), hb_rate("one", adults=1)]
    found = normalize.availability(availability(rates), CHECK_IN, CHECK_OUT, 1, 2, 0)
    assert [extra.rate_key for _, extra in found[0].rates] == ["ok"]
    rate, extra = found[0].rates[0]
    assert (rate.room_name, rate.board, rate.amount, rate.currency, rate.nights) == ("Double Standard", "Bed And Breakfast", Decimal("100.00"), "USD", 2)
    assert rate.cancellation == "free_until" and rate.free_cancellation_until == datetime.combine(CHECK_IN - timedelta(days=3), datetime.min.time()).replace(hour=19, minute=59)
    assert (found[0].star_rating, extra.rate_type, extra.rate_comments_id) == (4, "BOOKABLE", "102|166598|0")


def test_cancellation_kinds():
    past = (datetime.now() - timedelta(days=1)).isoformat()
    assert normalize.cancellation({"rateClass": "NRF"}, Decimal("1")) == ("non_refundable", None)
    assert normalize.cancellation({"cancellationPolicies": [{"amount": "100", "from": past}]}, Decimal("100"))[0] == "non_refundable"
    assert normalize.cancellation({"cancellationPolicies": [{"amount": "20", "from": past}]}, Decimal("100"))[0] == "charges_apply"
    assert normalize.cancellation({}, Decimal("100"))[0] == "charges_apply"


def test_content_photos_are_on_hotelbeds_server_general_first_and_safe():
    details = normalize.content(CONTENT["hotels"][0])
    assert details.content.images == ("https://photos.hotelbeds.com/giata/bigger/00/003424/main.jpg",
                                      "https://photos.hotelbeds.com/giata/bigger/00/003424/room.jpg")
    assert (details.content.address, details.content.city, details.phone) == ("Sheikh Zayed Road 1, 00000", "DUBAI", "+97140000000")


def test_destination_matching():
    items = normalize.destinations(DESTINATIONS)
    assert hotelbeds_hotels.match_destination(items, "Dubai")["code"] == "DXB"
    assert hotelbeds_hotels.match_destination(items, "Dubai, United Arab Emirates")["code"] == "DXB"
    assert hotelbeds_hotels.match_destination(items, "makk")["code"] == "MKX"
    assert hotelbeds_hotels.match_destination(items, "London") is None
    assert [d["code"] for d in hotelbeds_hotels.suggest(items, "dub")] == ["DXB", "DXX"]


# ---------- search ----------

def test_search_finds_hotelbeds_hotels_in_rupees_with_content():
    fake = FakeHotelbeds()
    view = run_search(fake)
    sent = next(body for method, path, _, body in fake.calls if path.endswith("/hotel-api/1.0/hotels"))
    assert sent["hotels"] == {"hotel": [3424]} and "destination" not in sent and sent["occupancies"] == [{"rooms": 1, "adults": 2, "children": 0}]
    assert sent["sourceMarket"] == "PK"
    content_call = next(params for _, path, params, _ in fake.calls if path.endswith("/hotel-content-api/1.0/hotels"))
    assert (content_call["destinationCode"], content_call["from"], content_call["to"]) == ("DXB", "1", "1000")
    hotel = view.hotels[0]
    assert (view.status, hotel.name, hotel.star_rating, hotel.address, hotel.source) == ("complete", "Desert Rose Hotel", 4, "Sheikh Zayed Road 1, 00000", "Hotelbeds")
    assert (hotel.rates[0].total.amount_minor, hotel.rates[0].total.currency, hotel.rates[0].bookable) == (2_800_000, "PKR", True)
    assert {p.name: p.status for p in view.providers} == {"RateHawk": "not_configured", "Hotelbeds": "responded"}
    assert "rateKey" not in view.model_dump_json() and "K1" not in view.model_dump_json()


def test_agency_and_staff_never_see_the_supplier_and_children_are_sent_with_ages():
    fake = FakeHotelbeds(avail=availability([hb_rate(children=1, adults=1)]))
    view = run_search(fake, STAFF, rooms=({"adults": 1, "children_ages": [7]},))
    sent = next(body for _, path, _, body in fake.calls if path.endswith("/hotel-api/1.0/hotels"))
    assert sent["occupancies"] == [{"rooms": 1, "adults": 1, "children": 1, "paxes": [{"type": "CH", "age": 7}]}]
    assert view.hotels[0].source is None and view.providers is None and view.hotels[0].rates[0].supplier_cost is None


def test_rooms_with_different_guests_leave_hotelbeds_out_and_destination_list_is_kept():
    fake = FakeHotelbeds()
    with pytest.raises(Exception):  # no supplier knows the destination for these rooms -> 422
        run_search(fake, rooms=({"adults": 2}, {"adults": 1}))
    assert not any(path.endswith("/hotel-api/1.0/hotels") for _, path, _, _ in fake.calls)
    run_search(fake)
    run_search(fake)
    assert sum(path.endswith("/locations/destinations") for _, path, _, _ in fake.calls) == 1
    assert sum(path.endswith("/hotel-content-api/1.0/hotels") for _, path, _, _ in fake.calls) == 1


def test_hotel_mandatory_selling_rate_is_the_lowest_price():
    fake = FakeHotelbeds(avail=availability([hb_rate(net="100.00", hotelMandatory=True, sellingRate="120.00")]))
    rate = run_search(fake).hotels[0].rates[0]
    assert (rate.total.amount_minor, rate.supplier_cost.amount_minor) == (3_360_000, 2_800_000)


def test_a_failing_hotelbeds_is_unavailable_without_names_for_staff():
    fake = FakeHotelbeds(avail={"error": {"code": "SYSTEM_ERROR", "message": "down"}})
    view = run_search(fake, STAFF)
    assert view.status == "unavailable" and view.providers is None


# ---------- price check and booking ----------

def test_bookable_rate_is_quoted_with_its_rate_comments_without_a_check_rate():
    fake = FakeHotelbeds()
    q = quote(fake)
    assert (q.total.amount_minor, q.price_changed, q.booking_enabled) == (2_800_000, False, True)
    assert q.rate_comments == "Tourism fee payable at the hotel."
    assert not any(path.endswith("/checkrates") for _, path, _, _ in fake.calls)


def test_recheck_rate_is_checked_and_a_new_price_reported():
    check = {"hotels": {"currency": "USD", "rooms": [{"rates": [hb_rate("K2", net="110.00", rate_type="BOOKABLE", rateComments="Check-in from 14:00.")]}]}}
    fake = FakeHotelbeds(avail=availability([hb_rate(rate_type="RECHECK")]), check=check)
    q = quote(fake)
    assert next(body for _, path, _, body in fake.calls if path.endswith("/checkrates"))["rooms"] == [{"rateKey": "K1"}]
    assert (q.total.amount_minor, q.price_changed, q.rate_comments) == (3_080_000, True, "Check-in from 14:00.")
    assert hotel_bookings.get_quote(q.quote_id, STAFF.user_id).book_hash == "K2"


def booked(status="CONFIRMED", net="100.00"):
    return {"booking": {"reference": "102-4352345", "clientReference": "TRV-H-000001", "status": status, "totalNet": net, "currency": "USD",
                        "holder": {"name": "Ali", "surname": "Khan"},
                        "hotel": {"code": 3424, "name": "Desert Rose Hotel", "categoryName": "4 STARS", "destinationName": "Dubai",
                                  "supplier": {"name": "HOTELBEDS DMCC", "vatNumber": "100000000000003"},
                                  "rooms": [{"rates": [{"rateComments": "Tourism fee payable at the hotel."}]}]}}}


def test_staff_booking_sends_the_rate_key_holder_and_guests_and_confirms(setup):
    fake = FakeHotelbeds(book=booked())
    q = quote(fake)
    view = asyncio.run(hotel_bookings.staff_book(book_request(q), STAFF, client_factory=fake.client))
    assert view.status == "confirmed"
    sent = next(body for method, path, _, body in fake.calls if method == "POST" and path.endswith("/bookings"))
    assert sent["rooms"] == [{"rateKey": "K1", "paxes": [{"roomId": 1, "type": "AD", "name": "Ali", "surname": "Khan"},
                                                         {"roomId": 1, "type": "AD", "name": "Sara", "surname": "Khan"}]}]
    assert sent["holder"] == {"name": "Ali", "surname": "Khan"} and sent["clientReference"] == view.reference
    row = setup.rows[view.reference]
    assert (row["provider"], row["supplier_order_id"], row["booking_status"], row["issuance_status"], row["is_test"]) == (
        "hotelbeds", "102-4352345", "confirmed", "issued", True)


def test_a_lost_booking_answer_is_checked_in_the_booking_list(setup):
    fake = FakeHotelbeds(book_error=httpx.ReadTimeout("slow"))
    q = quote(fake)
    view = asyncio.run(hotel_bookings.staff_book(book_request(q), STAFF, client_factory=fake.client))
    assert view.status == "processing" and setup.rows[view.reference]["issuance_status"] == "unknown"
    fake.listing = {"bookings": {"bookings": [{**booked()["booking"], "clientReference": view.reference}]}}
    checked = asyncio.run(hotel_bookings.check_status(view.reference, "u2", client_factory=fake.client))
    assert checked.status == "confirmed" and setup.rows[view.reference]["supplier_order_id"] == "102-4352345"
    assert fake.calls[-1][2]["clientReference"] == view.reference


def test_a_refused_booking_fails_and_nothing_is_booked(setup):
    fake = FakeHotelbeds()
    q = quote(fake)
    fake.book = None

    def refuse(request):
        if request.method == "POST" and request.url.path.endswith("/bookings"):
            return httpx.Response(400, json={"error": {"code": "INSUFFICIENT_ALLOTMENT", "message": "gone"}})
        return FakeHotelbeds.handler(fake, request)
    client = HotelbedsClient("https://hb.example", SecretStr("key"), SecretStr("secret"), writes_enabled=True, transport=httpx.MockTransport(refuse))
    view = asyncio.run(hotel_bookings.staff_book(book_request(q), STAFF, client_factory=lambda: client))
    assert view.status == "failed" and setup.rows[view.reference]["booking_status"] == "cancelled"


def test_staff_booking_is_refused_while_hotelbeds_writes_are_off():
    fake = FakeHotelbeds(book=booked())
    with patch.object(settings, "hotelbeds_write_enabled", False):
        q = quote(fake)
        assert q.booking_enabled is False
        with pytest.raises(hotel_bookings.HotelBookingError) as error:
            asyncio.run(hotel_bookings.staff_book(book_request(q), STAFF, client_factory=fake.client))
    assert error.value.code == "booking_off"


def test_voucher_is_travelians_pdf_with_the_payable_line(setup):
    fake = FakeHotelbeds(book=booked(), detail=booked())
    q = quote(fake)
    view = asyncio.run(hotel_bookings.staff_book(book_request(q), STAFF, client_factory=fake.client))
    document = asyncio.run(hotel_bookings.voucher(view.reference, client_factory=fake.client))
    assert document.content.startswith(b"%PDF") and document.content_type == "application/pdf"
    import fitz

    text = " ".join(page.get_text() for page in fitz.open(stream=document.content, filetype="pdf"))
    text = " ".join(text.split())
    for wanted in ("Desert Rose Hotel", "Sheikh Zayed Road 1", "102-4352345", view.reference, "Ali Khan", "Sara Khan", "Bed And Breakfast",
                   "Tourism fee payable at the hotel.", "Payable by HOTELBEDS DMCC", "VAT: 100000000000003", "+97140000000"):
        assert wanted in text, wanted


# ---------- safety (security review) ----------

def test_a_higher_confirmed_price_alerts_staff(setup):
    fake = FakeHotelbeds(book=booked(net="130.00"))
    q = quote(fake)
    view = asyncio.run(hotel_bookings.staff_book(book_request(q), STAFF, client_factory=fake.client))
    assert view.status == "confirmed"
    alert = hotel_bookings.notifications.booking_event.await_args
    assert alert.args[0] == "supplier_price_higher" and "130.00" in alert.kwargs["note"]


def test_a_paid_booking_that_cant_be_sent_fails_and_alerts_staff(setup):
    fake = FakeHotelbeds(book=booked())
    view = run_search(fake, hotel_bookings.BackOfficeUser("website", "website", NONE))
    rate = view.hotels[0].rates[0]
    website = BackOfficeUser("website", "website", NONE)
    q = asyncio.run(hotel_bookings.price_check(hotel_bookings.HotelPriceCheckRequest(search_id=view.search_id, rate_id=rate.id), website,
                                               client_factory=fake.client))
    with patch.object(settings, "public_hotel_booking_enabled", True):
        assert hotel_bookings.public_card_on(q.quote_id) is True
        with patch.object(settings, "hotelbeds_write_enabled", False):
            assert hotel_bookings.public_card_on(q.quote_id) is False  # no card charge for a stay that can't be booked
        reference, status = asyncio.run(hotel_bookings.website_book(book_request(q), website, True))
    assert status == "pending_payment"
    setup.rows[reference]["booking_status"] = "payment_received"
    with patch.object(settings, "hotelbeds_write_enabled", False):
        outcome = asyncio.run(hotel_bookings.book_at_supplier(reference, None, hotel_bookings.PAID_STATUSES, paid=True))
    assert outcome == "failed" and setup.rows[reference]["booking_status"] == "paid_not_ticketed"
    assert hotel_bookings.notifications.booking_event.await_args.args[0] == "paid_not_issued"


def test_a_paid_website_booking_hotelbeds_confirms_emails_the_customer(setup, request):
    fake = FakeHotelbeds(book=booked())
    website = BackOfficeUser("website", "website", NONE)
    view = run_search(fake, website)
    q = asyncio.run(hotel_bookings.price_check(hotel_bookings.HotelPriceCheckRequest(search_id=view.search_id, rate_id=view.hotels[0].rates[0].id),
                                               website, client_factory=fake.client))
    with patch.object(settings, "public_hotel_booking_enabled", True):
        reference, _ = asyncio.run(hotel_bookings.website_book(book_request(q), website, True))
    setup.rows[reference]["booking_status"] = "payment_received"
    outcome = asyncio.run(hotel_bookings.book_at_supplier(reference, None, hotel_bookings.PAID_STATUSES, client=fake.client(), paid=True))
    assert outcome == "confirmed"
    assert request.node.customer_emails == [(reference, "hotel_confirmed", "card")]


# ---------- issue 377: Testing / Live ----------

def test_a_testing_hotelbeds_is_asked_for_super_admin_only():
    from app.services import suppliers

    suppliers._settings = {"hotelbeds": {"status": "testing"}}
    suppliers.forget()
    try:
        with patch.object(suppliers, "_load", lambda: dict(suppliers._settings)):
            fake = FakeHotelbeds()
            assert run_search(fake, ADMIN).hotels and fake.calls
            for viewer in (STAFF, BackOfficeUser("website", "website", NONE)):
                fake = FakeHotelbeds()
                assert run_search(fake, viewer).hotels == [] and not fake.calls
            view = run_search(FakeHotelbeds(), ADMIN)
            rate_id = view.hotels[0].rates[0].id
            suppliers._settings = {"hotelbeds": {"status": "live"}}
            suppliers.forget()
            view = run_search(FakeHotelbeds(), STAFF)
            assert view.hotels
            suppliers._settings = {"hotelbeds": {"status": "testing"}}
            suppliers.forget()
            request = hotel_bookings.HotelPriceCheckRequest(search_id=view.search_id, rate_id=view.hotels[0].rates[0].id)
            with pytest.raises(hotel_bookings.HotelBookingError) as error:
                asyncio.run(hotel_bookings.price_check(request, STAFF, client_factory=FakeHotelbeds().client))
            assert error.value.code == "rate_not_found" and rate_id
    finally:
        suppliers._settings = {}
        suppliers.forget()
