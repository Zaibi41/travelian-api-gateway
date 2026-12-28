"""Customer emails (approved templates: app/services/email_templates.py) and the signed links they carry.

When: the hold (card, Book Only, bank transfer, JazzCash), the verified payment, the issued ticket, a paid booking that
isn't ticketed yet, a paid booking that can't be ticketed, a hold that ended, and a cancellation the supplier confirmed
(SooperFare cancel/check, a released group hold; only if the customer paid or was emailed about the booking before). Sent through SES to the booking's customer email when
NOTIFY_EMAIL_ENABLED is on. Every attempt is recorded on the booking (customer_email_sent / customer_email_not_sent with the
reason, e.g. SES sandbox refusing an unverified address), so the admin shows "Email not sent" and staff contact the
customer. Never raises: an email never changes or blocks a booking.

Signed link: a random token (only its SHA-256 is stored) that opens that one booking read-only on the website
(/my-bookings/view/<token>), expiring at the later of 30 days and 2 days after the last travel date.
"""

from __future__ import annotations

import json
import logging
import re
from datetime import datetime, timedelta, timezone
from typing import Any
from uuid import uuid4

from sqlalchemy import text
from starlette.concurrency import run_in_threadpool

from app.core.test_provider import is_test_reference
from app.core.config import settings
from app.core.titles import title_text
from app.db import agencies
from app.db.public_bookings import new_token, token_hash
from app.db.supplier_bookings import _event
from app.services import baggage, flight_words
from app.services import email_templates as t

logger = logging.getLogger(__name__)

KINDS = {"booking_held", "book_only_held", "bank_transfer", "jazzcash", "payment_received", "ticket_issued", "issuance_pending",
         "paid_not_ticketed", "hold_expired", "booking_cancelled",
         "hotel_request_received", "hotel_payment_received", "hotel_confirmed", "hotel_not_confirmed"}
# Website hotel bookings (no seats, no tickets): their own wording, built from the stay.
HOTEL_KINDS = {"hotel_request_received", "hotel_payment_received", "hotel_confirmed", "hotel_not_confirmed"}
# The emails that tell a customer their seats are held: a hold that ends is only mentioned to customers who got one.
HOLD_KINDS = ("booking_held", "book_only_held", "bank_transfer", "jazzcash")
LINK_DAYS = 30


# ---------- signed links ----------

def _travel_end(itinerary: list | None) -> datetime | None:
    days = [str(leg.get("departure_local") or "")[:10] for leg in itinerary or [] if isinstance(leg, dict)]
    days = [day for day in days if len(day) == 10]
    if not days:
        return None
    try:
        return datetime.fromisoformat(max(days)).replace(tzinfo=timezone.utc)
    except ValueError:
        return None


def link_expiry(now: datetime, itinerary: list | None) -> datetime:
    travel = _travel_end(itinerary)
    return max(now + timedelta(days=LINK_DAYS), travel + timedelta(days=2) if travel else now)


def create_link(booking_id: str, itinerary: list | None, purpose: str, now: datetime | None = None) -> str:
    """A new link token for one booking (only its hash is stored)."""
    token, hashed = new_token()
    now = now or datetime.now(timezone.utc)
    with agencies.application_engine().begin() as connection:
        connection.execute(text("INSERT INTO booking_view_links (id, booking_id, token_hash, purpose, expires_at) VALUES (:id, :b, :h, :p, :e)"),
                           {"id": str(uuid4()), "b": booking_id, "h": hashed, "p": purpose, "e": link_expiry(now, itinerary)})
    return token


def booking_for_link(token: str, now: datetime | None = None) -> str | None:
    """The booking reference a link opens, or None (unknown, malformed or expired). Marks the link used."""
    if not token or len(token) > 100:
        return None
    now = now or datetime.now(timezone.utc)
    with agencies.application_engine().begin() as connection:
        row = connection.execute(text(
            "SELECT l.id, b.reference FROM booking_view_links l JOIN bookings b ON b.id = l.booking_id"
            " WHERE l.token_hash = :h AND l.expires_at > :now"), {"h": token_hash(token), "now": now}).one_or_none()
        if row is None:
            return None
        connection.execute(text("UPDATE booking_view_links SET last_used_at = :now WHERE id = :id"), {"now": now, "id": row.id})
    return row.reference


def view_url(token: str) -> str:
    return f"{settings.public_site_url.rstrip('/')}/my-bookings/view/{token}"


# ---------- facts ----------

def _facts(reference: str) -> dict[str, Any] | None:
    with agencies.application_engine().begin() as connection:
        row = connection.execute(text(
            "SELECT b.id, b.reference, b.hold_expires_at, b.currency, b.total_minor, b.itinerary, b.product,"
            # A group booking's pnr is the supplier's: the customer gets only the airline's final PNR, once ticketed.
            " CASE WHEN b.product IS DISTINCT FROM 'group' THEN b.pnr"
            " WHEN b.booking_status = 'ticket_issued' OR b.issuance_status = 'issued' THEN b.supplier_response ->> 'final_pnr' END AS pnr,"
            " (COALESCE(b.supplier_response ->> 'sandbox', 'false') = 'true' OR (b.product = 'hotel' AND COALESCE(b.is_test, false))) AS sandbox,"
            " (SELECT COALESCE(SUM(p.amount_minor), 0) FROM booking_payments p WHERE p.booking_id = b.id) AS paid_minor,"
            " (SELECT COALESCE(SUM(p.card_fee_minor), 0) FROM booking_payments p WHERE p.booking_id = b.id)::bigint AS card_fee_minor,"
            " c.first_name AS c_first, c.last_name AS c_last, c.email AS c_email, b.provider_id"
            " FROM bookings b LEFT JOIN booking_customers c ON c.booking_id = b.id WHERE b.reference = :r"), {"r": reference}).mappings().one_or_none()
        if row is None:
            return None
        travelers = connection.execute(text("SELECT title, first_name, last_name, ticket_number FROM booking_travelers WHERE booking_id = :b ORDER BY position"),
                                       {"b": row["id"]}).all()
    return {**dict(row), "travelers": [(" ".join(filter(None, (title_text(tr.title), tr.first_name, tr.last_name))), tr.ticket_number) for tr in travelers]}


def _when(local: str | None) -> str | None:
    if not local:
        return None
    try:
        moment = datetime.fromisoformat(str(local)[:16])
        return f"{moment:%d %b %Y}, {moment:%H:%M}"
    except ValueError:
        return str(local)[:16].replace("T", " ")


def baggage_of(legs: list[dict]) -> str | None:
    """The booking's baggage in full words: one line when every flight has the same allowance, else per flight."""
    shown = [(f"{leg.get('origin') or '?'}–{leg.get('destination') or '?'}", baggage.of_segment(leg).detail()) for leg in legs]
    if not shown:
        return None
    if len({words for _, words in shown}) == 1:
        return shown[0][1]
    return "; ".join(f"{route}: {words}" for route, words in shown)


def _day(value) -> str:
    return f"{value:%d %b %Y}" if value else "—"


def hotel_booking_from(facts: dict[str, Any], link: str | None) -> t.Booking:
    """A hotel booking for the hotel_* emails: the stay and guests as the website shows them; no supplier, order or cost."""
    from app.db import hotel_bookings as hotel_store

    stored = hotel_store.read(facts["reference"])
    stay = stored.stay if stored else None
    guests = [" ".join(filter(None, (g.get("first_name"), g.get("last_name")))) for room in (stay.rooms if stay else []) for g in room.get("guests", [])]
    customer = " ".join(filter(None, (facts.get("c_first"), facts.get("c_last")))) or None
    hotel = None if stay is None else t.HotelStay(
        hotel_name=stay.hotel_name, city=stay.city, check_in=_day(stay.check_in), check_out=_day(stay.check_out), nights=stay.nights,
        room=stay.room_name or None, board=stay.board or None, rooms=max(len(stay.rooms), 1))
    return t.Booking(reference=facts["reference"], passengers=guests, amount_minor=facts["total_minor"] or 0, currency=facts["currency"] or "PKR",
                     paid_minor=facts.get("paid_minor") or None, card_fee_minor=int(facts.get("card_fee_minor") or 0),
                     customer_name=customer, view_url=link, hotel=hotel)


def _link_itinerary(facts: dict[str, Any]) -> list | None:
    """What the link's expiry is counted from: the flights, or a hotel's check-out day."""
    if facts.get("product") != "hotel":
        return facts.get("itinerary")
    from app.db import hotel_bookings as hotel_store

    stored = hotel_store.read(facts["reference"])
    return [{"departure_local": stored.stay.check_out.isoformat()}] if stored else None


def flights_of(legs: list[dict]) -> list[t.Flight]:
    """The email's route cards, one per flight, from the stored itinerary. A leg without both airports and a departure
    time gets no card (the plain route and travel date rows are shown instead)."""
    from app.services.itinerary_pdf import airline_of, city

    flights = []
    for leg in legs:
        origin, destination = str(leg.get("origin") or "").upper(), str(leg.get("destination") or "").upper()
        departs, arrives = str(leg.get("departure_local") or ""), str(leg.get("arrival_local") or "")
        if not (origin and destination and departs[:10]):
            return []
        try:
            date = f"{datetime.fromisoformat(departs[:10]):%a, %d %b %Y}"
        except ValueError:
            return []
        _, airline, number = airline_of(leg)
        flights.append(t.Flight(origin=origin, destination=destination, departs=departs[11:16], arrives=arrives[11:16],
                                origin_city=city(origin), destination_city=city(destination), date=date, airline=airline or "",
                                number=number or "", duration=flight_words.duration(leg.get("duration_minutes")),
                                stops=flight_words.stops(leg)))
    return flights


def itinerary_url(token: str) -> str:
    """The itinerary PDF behind the same signed link (app/api/routes/public.py)."""
    return f"{settings.public_api_url.rstrip('/')}/v1/public/booking-links/{token}/itinerary.pdf"


def booking_from(facts: dict[str, Any], link: str | None, download: str | None = None) -> t.Booking:
    """The template's booking: no supplier, cost or internal fields (the template data has none)."""
    legs = [leg for leg in facts.get("itinerary") or [] if isinstance(leg, dict)]
    route = " → ".join([legs[0].get("origin") or "?"] + [leg.get("destination") or "?" for leg in legs]) if legs else None
    airline = legs[0].get("airline_name") if legs else None
    flight = " / ".join(filter(None, (leg.get("flight_number") for leg in legs))) or None
    customer = " ".join(filter(None, (facts.get("c_first"), facts.get("c_last")))) or None
    return t.Booking(reference=facts["reference"], passengers=[name for name, _ in facts["travelers"]], amount_minor=facts["total_minor"] or 0,
                     currency=facts["currency"] or "PKR", pnr=facts.get("pnr"), route=route, baggage=baggage_of(legs), travel_date=_when(legs[0].get("departure_local")) if legs else None,
                     airline=airline, flight=flight, hold_expires_at=facts.get("hold_expires_at"), paid_minor=facts.get("paid_minor") or None, card_fee_minor=int(facts.get("card_fee_minor") or 0),
                     tickets=[(name, number) for name, number in facts["travelers"] if number], customer_name=customer, view_url=link,
                     flights=flights_of(legs), download_url=download)


def _accounts(kind: str) -> list[t.Account]:
    from app.services.public_booking import bank_accounts, jazzcash_accounts

    views = bank_accounts() if kind == "bank_transfer" else jazzcash_accounts()
    return [t.Account(bank_name=v.bank_name, account_title=v.account_title, account_number=v.account_number, iban=v.iban, qr_url=v.qr_url)
            for v in views]


def render(kind: str, booking: t.Booking, *, method: str = "card") -> t.Email:
    if kind == "booking_held":
        return t.booking_held(booking)
    if kind == "book_only_held":
        return t.book_only_held(booking)
    if kind in ("bank_transfer", "jazzcash"):
        return t.transfer_instructions(booking, _accounts(kind), "bank" if kind == "bank_transfer" else "jazzcash")
    if kind == "payment_received":
        return t.payment_received(booking, method)
    if kind == "ticket_issued":
        return t.ticket_issued(booking)
    if kind == "issuance_pending":
        return t.issuance_pending(booking)
    if kind == "paid_not_ticketed":
        return t.paid_not_ticketed(booking)
    if kind == "hold_expired":
        return t.hold_expired(booking)
    if kind == "booking_cancelled":
        return t.booking_cancelled(booking)
    if kind == "hotel_request_received":
        return t.hotel_request_received(booking)
    if kind == "hotel_payment_received":
        return t.hotel_payment_received(booking, method)
    if kind == "hotel_confirmed":
        return t.hotel_confirmed(booking)
    if kind == "hotel_not_confirmed":
        return t.hotel_not_confirmed(booking)
    raise ValueError(kind)


# ---------- sending ----------

def ses_send(to: str, email: t.Email) -> tuple[bool, str]:
    """Send one HTML + text email; (sent, reason in words)."""
    if not settings.notify_email_enabled:
        return False, "skipped: NOTIFY_EMAIL_ENABLED is off"
    try:
        import boto3

        answer = boto3.client("ses", region_name=settings.ses_region).send_email(
            Source=settings.notify_email_from, Destination={"ToAddresses": [to]}, ReplyToAddresses=[t.contact().email],
            Message={"Subject": {"Data": email.subject[:200], "Charset": "UTF-8"},
                     "Body": {"Html": {"Data": email.html, "Charset": "UTF-8"}, "Text": {"Data": email.text, "Charset": "UTF-8"}}})
        message_id = (answer or {}).get("MessageId") if isinstance(answer, dict) else None
        return True, f"sent id={message_id}" if message_id else "sent"  # the id ties a later bounce to this email (#59)
    except Exception as error:  # noqa: BLE001 - never blocks a booking
        code = getattr(error, "response", {}).get("Error", {}).get("Code") if hasattr(error, "response") else None
        detail = (getattr(error, "response", {}).get("Error", {}).get("Message") or "") if hasattr(error, "response") else ""
        if code == "MessageRejected" and "not verified" in detail.lower():
            return False, "refused by the email service: this address isn't approved yet (until AWS approves full sending, only approved addresses receive email)"
        if code == "MessageRejected":
            return False, f"refused by SES (MessageRejected: {detail[:120]})"
        if code == "AccessDenied":
            # SES sandbox with a sending policy limited to verified identities: only those addresses may receive email.
            # SES's own message names the address and account, so it isn't kept.
            return False, ("refused by the email service (AccessDenied): Travelian's AWS sending permission doesn't cover this address. "
                           "Until AWS approves full sending, only approved addresses receive email")
        return False, f"failed ({code or type(error).__name__})"


def _masked(to: str | None) -> str | None:
    return None if not to else (to[0] + "***" + to[to.index("@"):] if "@" in to else "***")


def _record(booking_id: str, kind: str, sent: bool, reason: str, to: str | None, method: str | None = None,
            actor: str | None = None) -> None:
    message_id = reason[len("sent id="):] if sent and reason.startswith("sent id=") else None
    with agencies.application_engine().begin() as connection:
        _event(connection, booking_id, actor, "customer_email_sent" if sent else "customer_email_not_sent",
               {"email": kind, "to": _masked(to), **({"method": method} if method and kind == "payment_received" else {}),
                **({"message_id": message_id} if message_id else {}),
                **({"resent": True} if actor else {}), **({} if sent else {"reason": reason})})


def _already_sent(booking_id: str, kind: str | tuple[str, ...]) -> bool:
    kinds = [kind] if isinstance(kind, str) else list(kind)
    with agencies.application_engine().begin() as connection:
        return bool(connection.scalar(text(
            "SELECT 1 FROM booking_events WHERE booking_id = :b AND action = 'customer_email_sent' AND details ->> 'email' = ANY(:k) LIMIT 1"),
            {"b": booking_id, "k": kinds}))


def deliver(reference: str, kind: str, *, method: str = "card", resend_by: str | None = None) -> tuple[bool, str]:
    """Build and send one customer email for a booking (once per kind), and record the outcome on it. Never raises.
    `resend_by`: a staff user's id: send it again even if it went before (gateway#53, admin Resend email)."""
    if is_test_reference(reference):  # travelian#380: a test booking never emails anyone
        return False, "test booking: no email is sent"
    try:
        facts = _facts(reference)
        if facts is None:
            return False, "booking not found"
        if facts.get("sandbox") and kind != "hotel_request_received":
            # A request books nothing at the supplier, so it's real even while hotels run on a supplier's test system.
            return False, "test booking: never emailed to a customer"
        if not resend_by and _already_sent(facts["id"], kind):
            return False, "already sent"
        if kind == "hold_expired" and facts.get("provider_id") == "fsd_ameer_e_millat":
            return False, "not needed"  # it says the seats are released, and this supplier's are not (released by hand)
        if kind == "hold_expired" and (facts.get("paid_minor") or not _already_sent(facts["id"], HOLD_KINDS)):
            # Only an unpaid hold the customer was emailed about (a paid one follows the paid-not-ticketed path).
            return False, "not needed"
        if kind == "booking_cancelled" and not (facts.get("paid_minor") or _already_sent(facts["id"], tuple(KINDS - {"booking_cancelled"}))):
            # The same rule as the hold-ended email: no surprise email for a staff hold the customer was never told about.
            return False, "not needed"
        to = (facts.get("c_email") or "").strip()
        if not to:
            _record(facts["id"], kind, False, "no customer email on the booking", None, actor=resend_by)
            return False, "no customer email on the booking"
        download = None
        try:
            token = create_link(facts["id"], _link_itinerary(facts), kind)
            link = view_url(token)
            if facts.get("product") in ("flight", "group"):
                download = itinerary_url(token)
        except Exception:  # noqa: BLE001 - no link (e.g. before the migration): the button falls back to My Bookings
            logger.warning("Booking link not created", extra={"reference": reference})
            link = None
        booking = hotel_booking_from(facts, link) if kind in HOTEL_KINDS else booking_from(facts, link, download)
        email = render(kind, booking, method=method)
        if _address_blocked(facts["id"]):
            # Bounced for good, or marked as spam, and the address hasn't been changed since (#59): don't send again.
            why = "address bounced or complained"
            _record(facts["id"], kind, False, why, to, method, actor=resend_by)
            return False, why
        sent, why = ses_send(to, email)
        _record(facts["id"], kind, sent, why, to, method, actor=resend_by)
        if not sent:
            logger.warning(f"Customer email not sent ({why})", extra={"reference": reference, "email_kind": kind})
        return sent, "sent" if sent else why
    except Exception as error:  # noqa: BLE001
        logger.error("Customer email failed", extra={"reference": reference, "email_kind": kind, "error_type": type(error).__name__})
        return False, f"failed ({type(error).__name__})"


async def send(reference: str, kind: str, *, method: str = "card") -> None:
    if kind not in KINDS:
        raise ValueError(kind)
    await run_in_threadpool(deliver, reference, kind, method=method)


_BLOCKED = ("Email blocked: AWS hasn't approved Travelian's email account for all addresses yet, so only approved addresses "
            "receive email. Call or WhatsApp the customer.")


def plain_reason(reason: str | None) -> str | None:
    """A send failure in plain words for staff (gateway#53); old stored reasons read the same way."""
    if not reason:
        return None
    low = reason.lower()
    if "accessdenied" in low or "not verified" in low or "isn't verified" in low or "isn't approved yet" in low:
        return _BLOCKED
    if reason == "address bounced or complained":
        return "Not sent: this address bounced or marked our email as spam. Fix the email address, then resend."
    if reason == "no customer email on the booking":
        return "No email address on the booking. Add one or contact the customer by phone."
    if low.startswith("failed ("):
        return f"The email service didn't answer ({reason[8:].rstrip(')')}). Try Resend email."
    return reason


def _details(event) -> dict[str, Any]:
    return event.details if isinstance(event.details, dict) else json.loads(event.details or "{}")


FIX_ADDRESS = "Contact the customer and fix the email address."


def _bounce_reason(details: dict[str, Any]) -> str:
    if details.get("type") == "complaint":
        return f"The customer marked this email as spam. {FIX_ADDRESS}"
    if details.get("bounce_type") == "Permanent":
        return f"Bounced: the address doesn't accept email. {FIX_ADDRESS}"
    return f"Bounced for now (mailbox full or not reachable). Try Resend later, or {FIX_ADDRESS[0].lower() + FIX_ADDRESS[1:]}"


def email_problems(events) -> list[dict[str, Any]]:
    """For the admin: customer emails whose last attempt wasn't sent or bounced (which email, to whom (masked), when,
    why, whether the address needs fixing). Changing the customer's address (#59) clears 'fix the address'."""
    latest: dict[str, Any] = {}
    changed_at = None
    for event in events:
        if event.action in ("customer_email_sent", "customer_email_not_sent", "customer_email_bounced"):
            details = _details(event)
            latest[details.get("email") or details.get("kind") or "unknown"] = (event, details)
        elif event.action == "customer_email_changed":
            changed_at = event.created_at
    problems = []
    for kind, (event, details) in latest.items():
        if event.action == "customer_email_sent":
            continue
        bounced = event.action == "customer_email_bounced"
        fixed = changed_at is not None and changed_at > event.created_at
        reason = (_bounce_reason(details) if bounced else plain_reason(details.get("reason")))
        if fixed and (bounced or details.get("reason") == "address bounced or complained"):
            reason, bounced = "The email address has been changed since. Resend this email to the new address.", False
        problems.append({"email": kind, "at": event.created_at, "to": details.get("to"), "reason": reason, "can_resend": kind in KINDS,
                         "fix_address": (bounced and details.get("bounce_type") != "Transient")
                                        or (not fixed and details.get("reason") == "address bounced or complained")})
    return problems


def _address_blocked(booking_id: str) -> bool:
    """A permanent bounce or a complaint on this booking after its address was last changed."""
    with agencies.application_engine().begin() as connection:
        return bool(connection.scalar(text(
            "SELECT 1 FROM booking_events b WHERE b.booking_id = :b AND b.action = 'customer_email_bounced'"
            " AND (b.details ->> 'type' = 'complaint' OR b.details ->> 'bounce_type' = 'Permanent')"
            " AND NOT EXISTS (SELECT 1 FROM booking_events c WHERE c.booking_id = :b AND c.action = 'customer_email_changed'"
            " AND c.created_at > b.created_at) LIMIT 1"), {"b": booking_id}))


EMAIL_PATTERN = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")


def change_address(reference: str, email: str, actor_user_id: str) -> str:
    """Staff fix the customer's email on this booking (#59). Logged (masked old and new). Returns the new address."""
    email = (email or "").strip()
    if not EMAIL_PATTERN.match(email) or len(email) > 254:
        raise ResendRefused(422, "Enter a valid email address, e.g. name@example.com.")
    facts = _facts(reference)
    if facts is None:
        raise ResendRefused(404, "Booking not found.")
    old = (facts.get("c_email") or "").strip()
    if old.lower() == email.lower():
        raise ResendRefused(409, "That's the same address. Enter the corrected one.")
    with agencies.application_engine().begin() as connection:
        updated = connection.execute(text("UPDATE booking_customers SET email = :e WHERE booking_id = :b"), {"e": email, "b": facts["id"]}).rowcount
        if not updated:
            raise ResendRefused(409, "This booking has no customer record to update.")
        _event(connection, facts["id"], actor_user_id, "customer_email_changed", {"from": _masked(old), "to": _masked(email)})
    return email


class ResendRefused(Exception):
    def __init__(self, status: int, message: str):
        super().__init__(message)
        self.status, self.message = status, message


def _attempts(booking_id: str, kind: str) -> list[dict[str, Any]]:
    with agencies.application_engine().begin() as connection:
        rows = connection.execute(text(
            "SELECT details FROM booking_events WHERE booking_id = :b AND action IN ('customer_email_sent', 'customer_email_not_sent')"
            " AND details ->> 'email' = :k ORDER BY created_at"), {"b": booking_id, "k": kind}).all()
    return [row.details if isinstance(row.details, dict) else json.loads(row.details or "{}") for row in rows]


def _last_payment_method(booking_id: str) -> str:
    with agencies.application_engine().begin() as connection:
        method = connection.scalar(text("SELECT method FROM booking_payments WHERE booking_id = :b ORDER BY received_at DESC LIMIT 1"),
                                   {"b": booking_id})
    return {"bank_transfer": "bank transfer", "jazzcash": "JazzCash", "1link": "1Link", "payfast": "card"}.get(method or "card", method or "card")


def resend(reference: str, kind: str, actor_user_id: str) -> tuple[bool, str]:
    """Admin Resend email (gateway#53): only an email this booking already had (sent or not), to the booking's customer
    email now. Recorded with who resent it. Returns (sent, the reason in plain words)."""
    if kind not in KINDS:
        raise ResendRefused(422, "This email can't be resent.")
    facts = _facts(reference)
    if facts is None:
        raise ResendRefused(404, "Booking not found.")
    attempts = _attempts(facts["id"], kind)
    if not attempts:
        raise ResendRefused(409, "This email was never sent for this booking, so there is nothing to resend.")
    method = next((a["method"] for a in reversed(attempts) if a.get("method")), None) or (
        _last_payment_method(facts["id"]) if kind == "payment_received" else "card")
    sent, why = deliver(reference, kind, method=method, resend_by=actor_user_id)
    return sent, ("Email sent to the customer." if sent else plain_reason(why) or why)
