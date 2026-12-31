"""Kyte booking (Book Flights). On Kyte's sandbox it is a test booking with no real seat, for back-office staff only; with
the live address and KYTE_LIVE_BOOKING_ENABLED it is a real one (the same steps), for back-office and agency users.

1. Fresh price check (Offer Details): the offer totals must still be exactly the priced ones, and the selling total the
   one the user confirmed.
2. Book Flights, never retried. Read live on the sandbox on 2 December 2026 (IndiGo, British Airways, easyJet): the answer
   has id, status "valid", ticketStatus "notTicketed", totalCost, currency and ticketTimeLimit, and no PNR: Kyte gives the
   PNR (and tickets) only once the booking is paid (app.services.issuance._issue_kyte, with a test card).
3. The booked total must equal the priced total; otherwise nothing is saved (an unpaid booking lapses by itself).
4. Saved held, unpaid, not issued, without a PNR. On the sandbox as a test booking (is_test; supplier_response.sandbox): no
   payment can be recorded on it (app.db.booking_payments) and no notification is sent.
"""

from __future__ import annotations

import logging
import re
from dataclasses import replace
from datetime import datetime, timezone

from starlette.concurrency import run_in_threadpool

from app.core.field_visibility import BackOfficeUser
from app.schemas.live_flights import FlightMoney, HoldRequest, HoldView
from app.services import live_flights, notifications
from app.vendors.flights.kyte import client as kyte
from app.vendors.flights.kyte import normalize

logger = logging.getLogger(__name__)

TITLES = {"MR": ("mr", "male"), "MASTER": ("master", "male"), "MRS": ("mrs", "female"), "MISS": ("miss", "female")}
TYPES = {"ADT": "adult", "CHD": "child", "INF": "infant"}
TEST_BOOKING = "Test booking: no real seat is held, and its ticket is a test ticket."
NO_PNR_YET = "The airline gives the PNR when the ticket is issued. Issue before the time limit: some airlines allow only minutes."
#: Kyte's own published sandbox test cards (its docs, "Testing Payments"): number, type, month, two-digit year, code.
#: They work on the sandbox only and aren't anyone's card.
TEST_CARDS = {
    "U2": ("4444333322221111", "visa", 3, 30, "737"), "BA": ("4263930000007395", "visa", 10, 30, "747"),
    "AA": ("345678000000007", "amex", 1, 30, "747"), "IB": ("4012999999999999", "amex", 12, 30, "491"),
    "AC": ("4012999999999999", "visa-debit", 10, 30, "747"), "QR": ("4539795097006388", "visa", 12, 30, "747"),
    "AY": ("4147200022000006", "visa-debit", 12, 30, "747"), "FR": ("5210000010001001", "mastercard", 12, 30, "747"),
    "6E": ("4444333322221111", "visa-debit", 6, 28, "789"), "W6": ("4917610000000000", "visa", 3, 30, "737"),
    "HV": ("5555555555554444", "mastercard", 3, 30, "737"), "V7": ("5210000010001001", "mastercard", 8, 27, "111"),
}


def _time_limit(value: object) -> datetime | None:
    try:
        parsed = datetime.fromisoformat(re.sub(r"(\.\d{6})\d+", r"\1", str(value)).replace("Z", "+00:00"))
    except ValueError:
        return None
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=timezone.utc)


# ---------- paying a test booking (app.services.issuance) ----------

def balance(booking: dict) -> tuple[int | None, str | None]:
    """What is still owed, in minor units, and its currency."""
    money = booking.get("currency") or {}
    return normalize.to_minor(booking.get("currentBalance"), money.get("decimals")), str(money.get("code") or "").upper() or None


def card_for(booking: dict, payer_id: str | None) -> dict | None:
    found = TEST_CARDS.get(str((booking.get("ticketingCarrier") or {}).get("code") or "").upper())
    if found is None:
        return None
    number, kind, month, year, code = found
    return {"number": number, "cardholderName": "Test Card", "valid": {"month": month, "year": year}, "security": code, "type": kind, "owner": payer_id or "1",
            "address": {"addressLines": ["1 Test Street"], "city": "London", "postalCode": "SW1A 1AA", "countryCode": "GB"}}


def record_locator(booking: dict) -> str | None:
    refs = [str(ref.get("reference") or "").strip().upper() for ref in booking.get("bookingRef") or [] if isinstance(ref, dict)]
    return next((ref for ref in refs if re.fullmatch(r"[A-Z0-9]{1,16}", ref)), None)


def ticket_numbers(booking: dict, travelers: list[tuple[int, str]]) -> dict[int, str]:
    """Our travelers' ticket numbers. Low-cost airlines have none; several travelers are matched only by staff, because
    Kyte's passenger ids after ticketing aren't the ones booked with."""
    numbers = [str(t.get("number")) for t in booking.get("ticketDetails") or [] if isinstance(t, dict) and t.get("type") == "eTicket" and t.get("number")]
    return {travelers[0][0]: numbers[0]} if len(travelers) == 1 and len(numbers) == 1 else {}


def summary(booking: dict) -> dict:
    return {key: booking.get(key) for key in ("status", "ticketStatus", "totalCost", "currentBalance", "bookingRef", "ticketDetails")}


def book_passengers(request: HoldRequest, slots: tuple[tuple[str, str], ...]) -> tuple[list[dict], list[tuple[list, str]]]:
    """Our travelers on Kyte's passenger ids (by type, in order), and the field errors."""
    errors: list[tuple[list, str]] = []
    out: list[dict] = []
    free = {kind: [pid for k, pid in slots if k == kind and pid] for kind in TYPES}
    contact = request.contact
    for index, passenger in enumerate(request.passengers):
        if not free[passenger.type]:
            errors.append((["passengers", index], "The fare doesn't have a seat for this passenger. Revalidate."))
            continue
        title, gender = TITLES.get((passenger.title or "").upper(), (None, None))
        if title is None:
            errors.append((["passengers", index, "title"], "Choose Mr, Mrs, Mstr or Miss."))
            continue
        row: dict = {"id": free[passenger.type].pop(0), "type": TYPES[passenger.type], "title": title, "gender": gender,
                     "firstName": (passenger.first_name or "").strip(), "lastName": (passenger.last_name or "").strip()}
        if passenger.date_of_birth:
            row["dateOfBirth"] = passenger.date_of_birth.isoformat()
        if passenger.id_type == "PSPT" and passenger.document_number and passenger.document_country and passenger.document_expiry:
            row["apisData"] = {"nationality": passenger.document_country, "travelDocType": "passport",
                               "travelDocNumber": passenger.document_number, "travelDocExpiry": passenger.document_expiry.isoformat()}
        if index == 0 and contact.phone:
            row["contactInformation"] = {"email": contact.email, "phone": [
                {"countryCode": contact.phone_code or "92", "number": contact.phone, "type": "Mobile"}]}
        out.append(row)
    return out, errors


async def hold(request: HoldRequest, viewer: BackOfficeUser, quote: live_flights.Quote, *, card, owner, links, warnings, factory=None) -> HoldView:
    from app.services import flight_holds  # late: flight_holds imports this module

    HoldError = flight_holds.HoldError
    sandbox = kyte.sandbox()
    client = (factory or kyte.configured_client)()
    # 1. Fresh price check.
    try:
        refs, currency, priced, _ = await live_flights.ky_price_selection(quote.request, quote.refs, lambda: client)
    except live_flights.RepriceError as error:
        raise HoldError(error.status, error.message, code=error.code) from None
    except kyte.KyteError:
        raise HoldError(502, "The flight supplier couldn't reprice this fare. Nothing was booked.", code="not_confirmed") from None
    confirmed = {kind: selling for kind, _, _, selling in quote.passengers}
    supplier_total = sum(number * cost for _, number, cost in priced)
    selling_total = sum(number * confirmed[kind] for kind, number, _ in priced) if all(kind in confirmed for kind, *_ in priced) else None
    adjust = live_flights.pricing_rules.for_fares(quote.refs, currency)
    if (selling_total is None or currency != request.confirmed_total.currency or selling_total != request.confirmed_total.amount_minor
            or supplier_total != quote.supplier_total_minor
            or any(confirmed[kind] < live_flights.lowest_selling(cost, adjust) for kind, _, cost in priced)):
        raise HoldError(409, "The price changed. Revalidate and confirm the new total. Nothing was booked.", code="price_changed")
    slots = refs[0].ky.passengers  # type: ignore[union-attr]
    if any(ref.ky.passengers != slots for ref in refs):  # type: ignore[union-attr]
        raise HoldError(409, "These two fares can't be booked together. Choose other fares. Nothing was booked.", code="hold_refused")
    passengers, errors = book_passengers(request, slots)
    if errors:
        raise HoldError(422, "Check the travelers' details.", code="invalid_passengers", field_errors=errors)

    # 2. Book. Never retried.
    try:
        answer = await client.book([ref.ky.offer_id for ref in refs], passengers, transaction_id=refs[0].ky.transaction_id)  # type: ignore[union-attr]
    except kyte.KyteError as error:
        if error.status is not None and 400 <= error.status < 500:
            raise HoldError(409, "The airline refused the booking. Check the travelers' details, or search again. Nothing was booked.",
                            code="hold_refused") from None
        raise HoldError(502, "The supplier didn't confirm the booking. Search again before trying again.", code="not_confirmed_hold") from None
    booking_id, expires_at = str(answer.get("id") or ""), _time_limit(answer.get("ticketTimeLimit"))
    if not booking_id and normalize.search_errors(answer):
        raise HoldError(409, "The airline refused the booking. Search again. Nothing was booked.", code="hold_refused")
    if not booking_id or answer.get("status") != "valid" or expires_at is None:
        logger.warning("Kyte booking not confirmed", extra={"status": answer.get("status"), "codes": normalize.search_errors(answer)[:5]})
        raise HoldError(502, "The supplier didn't confirm the booking. It wasn't saved. Search again.", code="not_confirmed_hold")
    # 3. The booked total.
    money = answer.get("currency") or {}
    booked = normalize.to_minor(answer.get("totalCost"), money.get("decimals"))
    if booked != supplier_total or str(money.get("code") or "").upper() != currency:
        logger.warning("Kyte booked total differs; booking not saved", extra={"booked": booked, "expected": supplier_total})
        raise HoldError(502, "The booked total differs from the price checked. The booking wasn't saved and lapses by itself. Search again.",
                        code="total_unverified")
    # 4. Save.
    costs = {kind: cost for kind, _, cost in priced}
    try:
        reference = await run_in_threadpool(lambda: flight_holds.save(
            None, is_test=sandbox, provider=kyte.NAME, pnr=None, supplier_ref=booking_id, hold_expires_at=expires_at, currency=currency,
            selling_total_minor=selling_total, supplier_total_minor=booked,
            supplier_response={"sandbox": sandbox, "payer_id": passengers[0]["id"], "booking": {key: answer.get(key) for key in (
                "id", "status", "ticketStatus", "totalCost", "currentBalance", "currency", "ticketTimeLimit", "acceptedPaymentMethods")},
                "transaction_id": refs[0].ky.transaction_id, "search": quote.request.model_dump(mode="json")},  # type: ignore[union-attr]
            actor_user_id=flight_holds.actor(viewer), customer=flight_holds._customer(request),
            travelers=[replace(t, selling_minor=confirmed.get(t.passenger_type), cost_minor=costs.get(t.passenger_type))
                       for t in flight_holds._travelers(request, links)],
            itinerary=[ref.segment for ref in refs if ref.segment], source=None, fare_breakdown=quote.fare_breakdown(),
            audit={"provider": kyte.NAME, "sandbox": sandbox, "time_limit": answer.get("ticketTimeLimit"), "selling_total_minor": selling_total,
                   "currency": currency, "total_source": "book_flights"},
        ))
    except Exception:
        logger.error("Kyte booking created but not saved", exc_info=True)
        raise HoldError(500, "The booking was created at the supplier but couldn't be saved. It lapses by itself.", code="not_saved") from None
    saved = await run_in_threadpool(flight_holds._save_people, request, reference, flight_holds.actor(viewer), owner, links,
                                    flight_holds.customer_card_document(card, request.passengers))
    if not sandbox:
        await notifications.booking_event(
            "hold_created", reference=reference, passenger=flight_holds._lead_name(request), route=flight_holds._route(refs),
            fare_minor=selling_total, currency=currency, pnr=None, hold_expires_at=expires_at)
    view = HoldView(booking_id=reference, time_limit=expires_at, selling_total=FlightMoney(amount_minor=selling_total, currency=currency),
                    warnings=[TEST_BOOKING, *warnings] if sandbox else [NO_PNR_YET, *warnings], saved_people=saved)
    if viewer.visibility.cost_and_margin:
        view.supplier_cost = FlightMoney(amount_minor=booked, currency=currency)
        view.profit = FlightMoney(amount_minor=selling_total - booked, currency=currency)
    return view
