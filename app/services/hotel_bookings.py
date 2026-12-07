"""Hotel booking through RateHawk (gateway#97): price check, booking, status and voucher.

Flow (RateHawk B2B v3, checked on the sandbox 8 Dec 2026):
1. Price check: the search's rate is found again on the hotel page (search/hp, by match_hash), and prebooked
   (hotel/prebook) for its final price and a book_hash. The quote is kept here for QUOTE_TTL, for the user who asked.
2. Book: hotel/order/booking/form (partner_order_id = our reference), then booking/finish with the guests and a
   `deposit` payment (Travelian's RateHawk balance), then booking/finish/status until "ok" or a final error.
   The sandbox took about two minutes; the gateway waits INLINE_WAIT_SECONDS, then keeps checking in the background
   and staff can "Check status" on the booking.
3. Voucher: hotel/order/document/voucher/download, fetched when asked (never stored).

Who books:
- Staff (Search > Hotels > Book): booked at once on Travelian's balance; the customer pays Travelian as for flights.
- Website, with PUBLIC_HOTEL_BOOKING_ENABLED and card payment on: the guest pays by card first; only after the payment
  gateway's verified result is the stay booked. If that booking fails, staff get a red alert (refund or rebook).
- Website otherwise: saved as a request (nothing booked, nothing charged); staff follow up.

Prices: Rs only (the USD rate from Settings converts USD rates). A rate that isn't in Rs can't be booked.
Never shown outside the gateway: book_hash, match_hash, RateHawk order IDs and amounts in the supplier's currency
(the last only to cost-and-margin viewers).
"""

from __future__ import annotations

import asyncio
import logging
import secrets
import time
from collections import OrderedDict
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal

from pydantic import BaseModel, EmailStr, Field, field_validator
from starlette.concurrency import run_in_threadpool

from app.core.config import settings
from app.core.field_visibility import BackOfficeUser
from app.db import hotel_bookings as store
from app.db.supplier_bookings import CustomerRecord
from app.schemas.hotels import HotelMoney
from app.services import hotel_search, notifications, suppliers
from app.vendors.hotels.ratehawk import normalize
from app.vendors.hotels.ratehawk.client import RateHawkClient, RateHawkError, RateHawkNotConfigured, configured_client

logger = logging.getLogger(__name__)

QUOTE_TTL_SECONDS = 30 * 60
MAX_QUOTES = 500
#: A website card booking may be paid for this long after it is created (the prebooked price is kept about an hour).
WEBSITE_PAY_MINUTES = 30
INLINE_WAIT_SECONDS = 25.0
#: Background status checks after the inline wait: seconds between checks (about 15 minutes in all).
BACKGROUND_CHECKS = (5.0,) * 12 + (15.0,) * 20 + (30.0,) * 16
#: RateHawk errors that don't mean the booking failed: its outcome is not known yet.
UNKNOWN_ERRORS = frozenset({"timeout", "unknown"})
#: A staff booking is 'held' (no time limit) while the hotel confirms it, 'confirmed' once it does and 'cancelled' if it
#: refuses: statuses the admin's booking list shows (it leaves 'hold_pending' / 'hold_failed' out).
STAFF_STATUSES = ("held",)
PAID_STATUSES = ("payment_received",)


class HotelBookingError(Exception):
    def __init__(self, status: int, message: str, code: str):
        super().__init__(code)
        self.status, self.message, self.code = status, message, code


# ---------- price check ----------

@dataclass
class Quote:
    id: str
    user_id: str
    expires_at: float
    hotel: normalize.HotelContent
    rate: normalize.Rate
    book_hash: str
    check_in: date
    check_out: date
    rooms: list[dict]  # [{"adults": n, "children_ages": [...]}]
    price: hotel_search.Price
    usd_to_pkr: Decimal | None


_quotes: OrderedDict[str, Quote] = OrderedDict()


def _store_quote(quote: Quote) -> None:
    now = time.time()
    for key in [key for key, value in _quotes.items() if value.expires_at <= now]:
        del _quotes[key]
    _quotes[quote.id] = quote
    while len(_quotes) > MAX_QUOTES:
        _quotes.popitem(last=False)


def get_quote(quote_id: str, user_id: str) -> Quote | None:
    quote = _quotes.get(quote_id)
    if quote is None or quote.user_id != user_id or quote.expires_at <= time.time():
        return None
    return quote


class HotelPriceCheckRequest(BaseModel):
    search_id: str = Field(min_length=8, max_length=64)
    rate_id: str = Field(min_length=8, max_length=64)


class QuoteRoom(BaseModel):
    adults: int
    children_ages: list[int] = []


class HotelQuoteView(BaseModel):
    quote_id: str = Field(description="Book with this ID until expires_at.")
    expires_at: datetime
    hotel_name: str
    star_rating: int | None = None
    city: str | None = None
    address: str | None = None
    room_type: str
    board: str
    check_in: date
    check_out: date
    nights: int
    rooms: list[QuoteRoom] = Field(description="Guests per room, as searched. Book with one name per guest.")
    total: HotelMoney = Field(description="Selling price for the whole stay, all rooms, in Rs.")
    cancellation: str
    free_cancellation_until: datetime | None = None
    price_changed: bool = Field(description="The price differs from the search's.")
    booking_enabled: bool = Field(description="This viewer can book it now (staff: hotel booking is switched on on this server).")
    supplier_cost: HotelMoney | None = Field(None, description="Only with the cost and margin permission.")


def writes_enabled() -> bool:
    return bool(settings.ratehawk_write_enabled)


async def price_check(request: HotelPriceCheckRequest, viewer: BackOfficeUser, client_factory=None) -> HotelQuoteView:
    session = hotel_search.get_session(request.search_id, viewer.user_id)
    if session is None:
        raise HotelBookingError(404, "This search has expired. Search again.", "search_expired")
    ref = session.rates.get(request.rate_id)
    if ref is None or ref.rate is None or ref.hotel is None:
        raise HotelBookingError(404, "This room is no longer in the results. Search again.", "rate_not_found")
    if not await suppliers.enabled("ratehawk"):
        raise HotelBookingError(503, "Hotel booking isn't available right now.", "not_configured")
    search = session.request
    common = {"checkin": search.check_in.isoformat(), "checkout": search.check_out.isoformat(), "residency": settings.ratehawk_residency,
              "language": settings.ratehawk_language, "currency": settings.ratehawk_currency,
              "guests": [{"adults": room.adults, "children": list(room.children_ages)} for room in search.rooms]}
    try:
        client = (client_factory or configured_client)()
        page = await client.hotel_page(hid=ref.hid, **common)
        raw_rates = next((h.get("rates") or [] for h in page.get("hotels") or [] if h.get("hid") == ref.hid), [])
        same = next((raw for raw in raw_rates if ref.match_hash and raw.get("match_hash") == ref.match_hash and raw.get("book_hash")), None)
        if same is None:
            raise HotelBookingError(409, "This room is no longer available at this price. Search again.", "rate_gone")
        answer = await client.prebook(same["book_hash"])
    except RateHawkNotConfigured:
        raise HotelBookingError(503, "Hotel booking isn't available right now.", "not_configured") from None
    except RateHawkError as error:
        suppliers.record("ratehawk", False, error.error_code)
        logger.warning("Hotel price check failed", extra={"error_code": error.error_code})
        if error.error_code in ("no_available_rates", "rate_not_found", "hotel_not_found", "sandbox_restriction"):
            raise HotelBookingError(409, "This room is no longer available at this price. Search again.", "rate_gone") from None
        raise HotelBookingError(502, "The hotel's price couldn't be checked. Try again.", "supplier_error") from None
    suppliers.record("ratehawk", True)
    raw = next((r for h in answer.get("hotels") or [] for r in h.get("rates") or []), None)
    checked = normalize.rate(raw) if raw else None
    book_hash = (raw or {}).get("book_hash")
    if checked is None or not book_hash:
        raise HotelBookingError(409, "This room is no longer available at this price. Search again.", "rate_gone")
    usd_to_pkr = await hotel_search.exchange_rate()
    priced = hotel_search.price(checked.amount, checked.currency, usd_to_pkr)
    if priced.currency != "PKR":
        raise HotelBookingError(409, "Hotel prices aren't available in Rs yet. Set the USD to PKR rate in Settings."
                                if viewer.user_id != "website" else "This hotel can't be booked online right now.", "no_rupee_price")
    searched = hotel_search.price(ref.rate.amount, ref.rate.currency, ref.usd_to_pkr)
    quote = Quote(id=secrets.token_urlsafe(16), user_id=viewer.user_id, expires_at=time.time() + QUOTE_TTL_SECONDS, hotel=ref.hotel,
                  rate=checked, book_hash=book_hash, check_in=search.check_in, check_out=search.check_out,
                  rooms=[{"adults": room.adults, "children_ages": list(room.children_ages)} for room in search.rooms],
                  price=priced, usd_to_pkr=usd_to_pkr)
    _store_quote(quote)
    view = _quote_view(quote, viewer, price_changed=searched.selling_minor != priced.selling_minor or searched.currency != priced.currency)
    return view


def _quote_view(quote: Quote, viewer: BackOfficeUser, price_changed: bool = False) -> HotelQuoteView:
    view = HotelQuoteView(
        quote_id=quote.id, expires_at=datetime.fromtimestamp(quote.expires_at, timezone.utc), hotel_name=quote.hotel.name,
        star_rating=quote.hotel.star_rating, city=quote.hotel.city, address=quote.hotel.address, room_type=quote.rate.room_name,
        board=quote.rate.board, check_in=quote.check_in, check_out=quote.check_out, nights=(quote.check_out - quote.check_in).days,
        rooms=[QuoteRoom(**room) for room in quote.rooms], total=HotelMoney(amount_minor=quote.price.selling_minor, currency="PKR"),
        cancellation=quote.rate.cancellation, free_cancellation_until=quote.rate.free_cancellation_until, price_changed=price_changed,
        booking_enabled=writes_enabled() if viewer.user_id != "website" else True,
    )
    if viewer.visibility.cost_and_margin:
        view.supplier_cost = HotelMoney(amount_minor=quote.price.cost_minor, currency="PKR")
    return view


# ---------- booking requests ----------

_NAME = r"^[A-Za-z][A-Za-z .'-]{0,49}$"


class HotelGuest(BaseModel):
    first_name: str = Field(min_length=1, max_length=50, pattern=_NAME)
    last_name: str = Field(min_length=1, max_length=50, pattern=_NAME)

    @field_validator("first_name", "last_name", mode="before")
    @classmethod
    def strip(cls, value):
        return value.strip() if isinstance(value, str) else value


class HotelRoomGuests(BaseModel):
    guests: list[HotelGuest] = Field(min_length=1, max_length=10, description="Adults first, then children, in the searched order.")


class HotelContact(BaseModel):
    first_name: str = Field(min_length=1, max_length=50, pattern=_NAME)
    last_name: str = Field(min_length=1, max_length=50, pattern=_NAME)
    phone_code: str = Field(min_length=1, max_length=4, pattern=r"^\d{1,4}$")
    phone: str = Field(min_length=6, max_length=15, pattern=r"^\d{6,15}$")
    email: EmailStr


class HotelBookRequest(BaseModel):
    quote_id: str = Field(min_length=8, max_length=64)
    confirmed_total: HotelMoney = Field(description="The total the user saw on the price check: refused if it changed.")
    contact: HotelContact
    rooms: list[HotelRoomGuests] = Field(min_length=1, max_length=9)


class HotelBookingView(BaseModel):
    reference: str
    status: str = Field(description="confirmed: booked at the hotel; processing: being confirmed (check again shortly); "
                                    "failed: not booked, nothing charged; requested: a request staff follow up; pending_payment: pay to book.")
    message: str


def _checked(request: HotelBookRequest, viewer: BackOfficeUser) -> Quote:
    quote = get_quote(request.quote_id, viewer.user_id)
    if quote is None:
        raise HotelBookingError(404, "The price check has expired. Check the price again.", "quote_expired")
    if request.confirmed_total.amount_minor != quote.price.selling_minor or request.confirmed_total.currency != "PKR":
        raise HotelBookingError(409, "The price has changed. Check the price again.", "price_changed")
    if len(request.rooms) != len(quote.rooms):
        raise HotelBookingError(422, f"Enter the guests for {len(quote.rooms)} room(s).", "rooms_mismatch")
    for number, (room, searched) in enumerate(zip(request.rooms, quote.rooms), start=1):
        wanted = searched["adults"] + len(searched["children_ages"])
        if len(room.guests) != wanted:
            raise HotelBookingError(422, f"Room {number}: enter a name for each of the {wanted} guest(s).", "guests_mismatch")
    return quote


def _stay(quote: Quote, request: HotelBookRequest) -> store.Stay:
    rooms = [{"adults": searched["adults"], "children_ages": searched["children_ages"],
              "guests": [{"first_name": g.first_name, "last_name": g.last_name} for g in room.guests]}
             for room, searched in zip(request.rooms, quote.rooms)]
    return store.Stay(hotel_name=quote.hotel.name, address=quote.hotel.address, city=quote.hotel.city, country_code=quote.hotel.country_code,
                      star_rating=quote.hotel.star_rating, check_in=quote.check_in, check_out=quote.check_out,
                      nights=(quote.check_out - quote.check_in).days, room_name=quote.rate.room_name, board=quote.rate.board,
                      cancellation=quote.rate.cancellation, free_cancellation_until=quote.rate.free_cancellation_until, rooms=rooms,
                      supplier_amount=quote.rate.amount, supplier_currency=quote.rate.currency, exchange_rate=quote.usd_to_pkr)


def _customer(contact: HotelContact) -> CustomerRecord:
    return CustomerRecord(contact.first_name, contact.last_name, contact.phone_code, contact.phone, str(contact.email))


def _sandbox() -> bool:
    return "sandbox" in (settings.ratehawk_endpoint or "")


async def staff_book(request: HotelBookRequest, viewer: BackOfficeUser, client_factory=None) -> HotelBookingView:
    """Search > Hotels > Book: booked at RateHawk now, on Travelian's balance."""
    quote = _checked(request, viewer)
    if not writes_enabled():
        raise HotelBookingError(409, "Hotel booking is switched off on this server.", "booking_off")
    client = (client_factory or configured_client)()
    reference = await run_in_threadpool(lambda: store.create(
        status="held", currency="PKR", total_minor=quote.price.selling_minor, cost_minor=quote.price.cost_minor,
        actor_user_id=viewer.user_id, channel="staff", customer=_customer(request.contact), stay=_stay(quote, request),
        book_hash=quote.book_hash, hold_expires_at=None, audit_details={"hotel": quote.hotel.name}, is_test=_sandbox()))
    _quotes.pop(quote.id, None)
    status = await book_at_supplier(reference, viewer.user_id, STAFF_STATUSES, client=client)
    return HotelBookingView(reference=reference, status=status, message=STATUS_MESSAGES[status])


STATUS_MESSAGES = {
    "confirmed": "Booked. The hotel voucher is on the booking.",
    "processing": "The hotel is confirming the booking. This can take a few minutes; the booking updates by itself.",
    "failed": "The hotel couldn't confirm this booking, so nothing was booked. Search again or choose another room.",
    "requested": "Request received. Travelian's team will confirm the room and arrange payment.",
    "pending_payment": "Pay to confirm the booking.",
}


# ---------- booking at RateHawk ----------

_running: dict[str, asyncio.Task] = {}


def _ip() -> str:
    return settings.ratehawk_user_ip or "127.0.0.1"


async def book_at_supplier(reference: str, actor: str | None, allowed: tuple[str, ...], *, client: RateHawkClient | None = None,
                           paid: bool = False) -> str:
    """Book a saved hotel booking at RateHawk once. Returns confirmed | processing | failed."""
    if not await run_in_threadpool(store.claim_booking, reference, reference, actor, allowed):
        stored = await run_in_threadpool(store.read, reference)
        return _view_status(stored) if stored else "failed"
    stored = await run_in_threadpool(store.read, reference)
    try:
        client = client or configured_client()
        form = await client.booking_form(partner_order_id=reference, book_hash=stored.book_hash or "", language=settings.ratehawk_language,
                                          user_ip=_ip())
        payment = next((p for p in form.get("payment_types") or [] if p.get("type") == "deposit"), None)
        amount = normalize._decimal((payment or {}).get("amount"))
        if payment is None or amount is None or (payment.get("currency_code") or "").upper() != stored.stay.supplier_currency:
            return await _failed(reference, actor, "no_deposit_payment", paid)
        if amount > stored.stay.supplier_amount:
            return await _failed(reference, actor, "price_increased", paid)
        await client.booking_finish({
            "user": {"email": stored.customer.email if stored.customer else settings.ratehawk_contact_email or "",
                     "phone": f"+{stored.customer.phone_code}{stored.customer.phone}" if stored.customer else ""},
            "partner": {"partner_order_id": reference},
            "language": settings.ratehawk_language,
            "rooms": [{"guests": [{"first_name": g["first_name"], "last_name": g["last_name"]} for g in room["guests"][:room["adults"]]]
                       + [{"first_name": g["first_name"], "last_name": g["last_name"], "is_child": True, "age": age}
                          for g, age in zip(room["guests"][room["adults"]:], room["children_ages"])]}
                      for room in stored.stay.rooms],
            "payment_type": {"type": "deposit", "amount": payment["amount"], "currency_code": payment["currency_code"]},
        })
    except RateHawkError as error:
        logger.warning("Hotel booking not placed", extra={"reference": reference, "error_code": error.error_code})
        if error.error_code in UNKNOWN_ERRORS or error.status is None or (error.status or 0) >= 500:
            # The call may have reached RateHawk: the outcome is checked, never assumed.
            await run_in_threadpool(lambda: store.set_result(reference, booking_status=None, issuance_status="unknown", supplier_status="unknown",
                                                             actor=actor, action="hotel_booking_unknown", details={"error_code": error.error_code}))
            _watch(reference, client, paid)
            return "processing"
        return await _failed(reference, actor, error.error_code, paid)
    outcome = await _wait(reference, client, INLINE_WAIT_SECONDS)
    if outcome == "processing":
        _watch(reference, client, paid)
        return "processing"
    return await _finish(reference, client, actor, outcome, paid)


async def _wait(reference: str, client: RateHawkClient, seconds: float) -> str:
    """ok | failed:<code> | processing (still not final after `seconds`)."""
    deadline = time.monotonic() + seconds
    pause = 2.0
    while True:
        try:
            state, code = await client.finish_status(reference)
        except RateHawkError:
            state, code = "error", "unknown"
        if state == "ok":
            return "ok"
        if state == "error" and code not in UNKNOWN_ERRORS:
            return f"failed:{code}"
        if time.monotonic() + pause > deadline:
            return "processing"
        await asyncio.sleep(pause)
        pause = min(pause * 1.5, 5.0)


def _watch(reference: str, client: RateHawkClient, paid: bool) -> None:
    if reference in _running and not _running[reference].done():
        return

    async def run() -> None:
        try:
            for pause in BACKGROUND_CHECKS:
                await asyncio.sleep(pause)
                outcome = await _wait(reference, client, 0)
                if outcome != "processing":
                    await _finish(reference, client, None, outcome, paid)
                    return
            await run_in_threadpool(lambda: store.set_result(reference, booking_status=None, issuance_status="unknown", supplier_status="unknown",
                                                             actor=None, action="hotel_booking_unknown", details={"reason": "no_final_status"}))
        except Exception as error:  # noqa: BLE001 - staff can still Check status
            logger.warning("Hotel booking check stopped", extra={"reference": reference, "exception_type": type(error).__name__})
        finally:
            _running.pop(reference, None)

    _running[reference] = asyncio.get_running_loop().create_task(run())


async def _finish(reference: str, client: RateHawkClient, actor: str | None, outcome: str, paid: bool) -> str:
    if outcome == "ok":
        order_id = None
        try:
            order = await client.order_info(reference, settings.ratehawk_language)
            order_id = str(order.get("order_id")) if order and order.get("order_id") else None
        except RateHawkError as error:
            logger.warning("Hotel order not read after booking", extra={"reference": reference, "error_code": error.error_code})
        await run_in_threadpool(lambda: store.set_result(reference, booking_status="confirmed", issuance_status="issued", supplier_status="ok",
                                                         actor=actor, action="hotel_booking_confirmed", details={}, supplier_order_id=order_id))
        return "confirmed"
    return await _failed(reference, actor, outcome.split(":", 1)[-1], paid)


async def _failed(reference: str, actor: str | None, code: str, paid: bool) -> str:
    await run_in_threadpool(lambda: store.set_result(
        reference, booking_status="paid_not_ticketed" if paid else "cancelled", issuance_status="not_issued", supplier_status=f"error:{code}"[:32],
        actor=actor, action="hotel_booking_failed", details={"error_code": code}))
    if paid:
        stored = await run_in_threadpool(store.read, reference)
        await notifications.booking_event(
            "paid_not_issued", reference=reference, passenger=_lead(stored), route=stored.stay.hotel_name if stored else None,
            fare_minor=stored.total_minor if stored else None, currency=stored.currency if stored else None, pnr=None, hold_expires_at=None,
            note="Website hotel booking paid by card, but the hotel couldn't confirm it. Rebook the stay or refund the customer.")
    return "failed"


def _lead(stored: store.StoredStay | None) -> str | None:
    if stored is None or not stored.stay.rooms or not stored.stay.rooms[0].get("guests"):
        return None
    guest = stored.stay.rooms[0]["guests"][0]
    return f"{guest['first_name']} {guest['last_name']}"


def _view_status(stored: store.StoredStay) -> str:
    if stored.booking_status == "confirmed" and stored.issuance_status == "issued":
        return "confirmed"
    if stored.issuance_status in ("processing", "unknown"):
        return "processing"
    if stored.booking_status in ("hold_failed", "paid_not_ticketed") or (stored.supplier_status or "").startswith("error:"):
        return "failed"
    if stored.booking_status == "requested":
        return "requested"
    return "pending_payment"


async def check_status(reference: str, actor: str, client_factory=None) -> HotelBookingView:
    """Staff: ask RateHawk again for a booking still being confirmed (or whose outcome wasn't known)."""
    stored = await run_in_threadpool(store.read, reference)
    if stored is None:
        raise HotelBookingError(404, "Hotel booking not found.", "not_found")
    if stored.issuance_status in ("processing", "unknown") and stored.partner_order_id:
        client = (client_factory or configured_client)()
        outcome = await _wait(reference, client, 0)
        if outcome != "processing":
            await _finish(reference, client, actor, outcome, paid=stored.booking_status in PAID_STATUSES)
        stored = await run_in_threadpool(store.read, reference)
    status = _view_status(stored)
    return HotelBookingView(reference=reference, status=status, message=STATUS_MESSAGES[status])


def start_after_verified_card_payment(reference: str) -> None:
    """Called only after a verified card payment made a website hotel booking fully paid: book the stay now."""

    async def run() -> None:
        try:
            await run_in_threadpool(lambda: store.set_result(reference, booking_status="payment_received", issuance_status="not_issued",
                                                             supplier_status="paid", actor=None, action="hotel_booking_paid", details={}))
            await book_at_supplier(reference, None, PAID_STATUSES, paid=True)
        except Exception as error:  # noqa: BLE001 - staff are alerted by the booking's state
            logger.warning("Paid hotel booking not placed", extra={"reference": reference, "exception_type": type(error).__name__})

    asyncio.get_running_loop().create_task(run())


async def voucher(reference: str, client_factory=None):
    stored = await run_in_threadpool(store.read, reference)
    if stored is None or stored.issuance_status != "issued":
        raise HotelBookingError(404, "The voucher is ready once the hotel confirms the booking.", "no_voucher")
    try:
        client = (client_factory or configured_client)()
        return await client.voucher(reference, settings.ratehawk_language)
    except RateHawkError as error:
        logger.warning("Hotel voucher not downloaded", extra={"reference": reference, "error_code": error.error_code})
        raise HotelBookingError(502, "The voucher couldn't be downloaded. Try again in a minute.", "voucher_failed") from None


# ---------- website ----------

def public_card_on() -> bool:
    return bool(settings.public_hotel_booking_enabled)


async def website_book(request: HotelBookRequest, viewer: BackOfficeUser, card_allowed: bool) -> tuple[str, str]:
    """A website booking: card on -> pending payment (booked after the verified payment); otherwise a request. (reference, status)."""
    quote = _checked(request, viewer)
    pay = public_card_on() and card_allowed
    status = "pending_payment" if pay else "requested"
    reference = await run_in_threadpool(lambda: store.create(
        status=status, currency="PKR", total_minor=quote.price.selling_minor, cost_minor=quote.price.cost_minor, actor_user_id=None,
        channel="website", customer=_customer(request.contact), stay=_stay(quote, request), book_hash=quote.book_hash,
        hold_expires_at=datetime.now(timezone.utc) + timedelta(minutes=WEBSITE_PAY_MINUTES) if pay else None,
        audit_details={"hotel": quote.hotel.name}, reference_prefix="TRV-H-" if pay else "TRV-R-", is_test=_sandbox()))
    _quotes.pop(quote.id, None)
    if not pay:
        await notifications.booking_event(
            "booking_requested", reference=reference, passenger=f"{request.contact.first_name} {request.contact.last_name}",
            route=f"{quote.hotel.name}, {quote.check_in:%d %b} - {quote.check_out:%d %b %Y}", fare_minor=quote.price.selling_minor,
            currency="PKR", pnr=None, hold_expires_at=None,
            note="Website hotel request: nothing is booked or charged. Confirm the room and payment with the customer, then book it in Search > Hotels.")
    return reference, status
