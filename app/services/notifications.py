"""Staff notifications (B1): a hold, a booking request, a restricted-airline request, or a card payment on a website
flight (paid and pending issuance, issued automatically, or automatic issuance failed).

Every notification is written to admin_notifications (shown in the admin) in its own transaction, after the booking is
saved. Email goes through Amazon SES when NOTIFY_EMAIL_ENABLED is on and the server has AWS credentials; an email
failure is logged and never changes the booking. No passenger documents, dates of birth or contact details beyond the
lead passenger's name are included.
"""

from __future__ import annotations

import json
import logging
from datetime import datetime
from typing import Any
from uuid import uuid4

from sqlalchemy import text
from starlette.concurrency import run_in_threadpool

from app.core.config import settings
from app.core.test_provider import is_test_reference
from app.db import agencies
from app.services import notification_settings

logger = logging.getLogger(__name__)

KINDS = {"hold_created", "booking_requested", "restricted_request", "bank_transfer_hold", "paid_issuance_pending", "auto_issued",
         "auto_issue_failed", "paid_not_ticketed", "book_only_hold", *("paid_not_issued", "paid_not_issued_30m", "paid_hold_lost"),
         "contact_message", "ticket_deadline", "agency_application", "agency_deposit", "supplier_booking_unconfirmed",
         "supplier_release_by_hand"}

#: Red alerts: a customer paid by card and has no ticket. Shown as urgent in the admin (Notifications > Booking alerts).
URGENT_KINDS = frozenset({"paid_not_issued", "paid_not_issued_30m", "paid_hold_lost", "low_supplier_balance"})


def _money(amount_minor: int | None, currency: str | None) -> str:
    if amount_minor is None or not currency:
        return "—"
    label = "Rs" if currency == "PKR" else currency
    whole, paisa = divmod(amount_minor, 100)
    return f"{label} {whole:,}" + (f".{paisa:02d}" if paisa else "")


def _record(kind: str, reference: str | None, title: str, details: dict[str, Any]) -> str:
    notification_id = str(uuid4())
    with agencies.application_engine().begin() as connection:
        booking_id = connection.scalar(text("SELECT id FROM bookings WHERE reference = :r"), {"r": reference}) if reference else None
        connection.execute(
            text("INSERT INTO admin_notifications (id, kind, booking_id, reference, title, details) VALUES (:id, :k, :b, :r, :t, CAST(:d AS jsonb))"),
            {"id": notification_id, "k": kind, "b": booking_id, "r": reference, "t": title[:200], "d": json.dumps(details, default=str)},
        )
    return notification_id


def _mark_emailed(notification_id: str) -> None:
    with agencies.application_engine().begin() as connection:
        connection.execute(text("UPDATE admin_notifications SET emailed = true WHERE id = :id"), {"id": notification_id})


def recipients() -> list[str]:
    """System > Settings, or NOTIFY_EMAILS until it is saved there."""
    return list(notification_settings.current()["emails"])


def email_on() -> bool:
    """The server's master switch, and not turned off in System > Settings."""
    return settings.notify_email_enabled and bool(notification_settings.current()["email_enabled"])


def email_configured() -> bool:
    """Email alerts are switched on and have someone to go to (SES itself is only known when a send is tried)."""
    return bool(email_on() and recipients())


def _message(subject: str, body: str, html: str | None) -> dict:
    content = {"Text": {"Data": body, "Charset": "UTF-8"}}
    if html:
        content["Html"] = {"Data": html, "Charset": "UTF-8"}
    return {"Subject": {"Data": subject[:200], "Charset": "UTF-8"}, "Body": content}


def _send_email(subject: str, body: str, html: str | None = None) -> bool:
    if not email_on() or not recipients():
        return False
    try:
        import boto3

        boto3.client("ses", region_name=settings.ses_region).send_email(
            Source=settings.notify_email_from, Destination={"ToAddresses": recipients()}, Message=_message(subject, body, html))
        return True
    except Exception as error:  # noqa: BLE001 - email never blocks or changes a booking
        logger.warning("Staff notification email not sent", extra={"error_type": type(error).__name__})
        return False


#: The staff email's status badge per kind.
_BADGES = {"hold_created": "Seats held", "bank_transfer_hold": "Seats held", "book_only_hold": "Seats held",
           "booking_requested": "New request", "restricted_request": "New request", "paid_issuance_pending": "Paid",
           "auto_issued": "Ticket issued", "auto_issue_failed": "Action needed", "paid_not_ticketed": "Action needed",
           "payment_slip_uploaded": "Payment slip", "possible_double_booking": "Check", "supplier_price_higher": "Check",
           "supplier_booking_unconfirmed": "Check", "supplier_release_by_hand": "Action needed"}
#: The hold emails' heading and first line (travelian#422, the approved staff design).
_HOLDS = ("hold_created", "bank_transfer_hold", "book_only_hold")


def _staff_facts(reference: str) -> dict[str, Any]:
    """What the staff email shows from the booking itself: flight, travel date, who booked, the provider's name (staff
    only) and the fare. Empty when the booking can't be read: the email still goes with what the caller passed."""
    from app.services import suppliers

    try:
        with agencies.application_engine().begin() as connection:
            row = connection.execute(text(
                "SELECT b.provider_id, b.itinerary, b.currency, b.total_minor, b.created_by_user_id, a.name AS agency_name"
                " FROM bookings b LEFT JOIN agencies a ON a.id = COALESCE(b.agency_id, (SELECT x.agency_id FROM agency_cognito_assignments x"
                " WHERE x.user_id = b.created_by_user_id LIMIT 1)) WHERE b.reference = :r"), {"r": reference}).mappings().one_or_none()
        if row is None:
            return {}
        legs = [leg for leg in row["itinerary"] or [] if isinstance(leg, dict)]
        day = str(legs[0].get("departure_local") or "")[:10] if legs else ""
        return {
            "route": " → ".join([legs[0].get("origin") or "?"] + [leg.get("destination") or "?" for leg in legs]) if legs else None,
            "travel_date": f"{datetime.fromisoformat(day):%a, %d %b %Y}" if day else None,
            "flight": " / ".join(str(leg["flight_number"]) for leg in legs if leg.get("flight_number")) or None,
            "booked_by": row["agency_name"] or ("Customer (website)" if row["created_by_user_id"] is None else "Travelian staff"),
            "provider": next((s.name for s in suppliers.SUPPLIERS if s.code == row["provider_id"]), None),
            "fare": _money(row["total_minor"], row["currency"]) if row["total_minor"] is not None else None,
        }
    except Exception as error:  # noqa: BLE001 - extra detail never stops a notification
        logger.warning("Staff email booking detail not read", extra={"reference": reference, "error_type": type(error).__name__})
        return {}


async def booking_event(kind: str, *, reference: str, passenger: str | None, route: str | None, fare_minor: int | None,
                        currency: str | None, pnr: str | None, hold_expires_at: datetime | None, note: str | None = None) -> None:
    """Record and email one staff notification. Never raises: the booking it reports is already saved."""
    if is_test_reference(reference):  # travelian#380: a test booking never sends a message
        return
    titles = {
        "hold_created": "Seats held",
        "booking_requested": "New booking request",
        "restricted_request": "Request to book (restricted airline): no supplier hold",
        "bank_transfer_hold": "Held for bank transfer: payment pending",
        "book_only_hold": "Held (Book Only) — no payment yet",
        "paid_issuance_pending": "Paid by card: issuance pending",
        "auto_issued": "Paid by card: ticket issued automatically",
        "auto_issue_failed": "Paid by card: automatic issuance failed, issue by hand",
        "paid_not_ticketed": "Paid, not ticketed: refund or rebook",
        "payment_slip_uploaded": "Payment slip uploaded: check and confirm",
        "possible_double_booking": "Possible double booking: check before taking payment",
        "supplier_price_higher": "Booked at a higher supplier price: check the cost",
        "supplier_booking_unconfirmed": "Supplier booking not confirmed: check with the supplier",
        "supplier_release_by_hand": "Release by hand at the supplier",
    }
    title = f"{titles.get(kind, 'Booking')}: {reference}"
    details = {"reference": reference, "passenger": passenger, "route": route, "fare": _money(fare_minor, currency),
               "pnr": pnr, "hold_expires_at": hold_expires_at.isoformat() if hold_expires_at else None, "note": note}
    try:
        notification_id = await run_in_threadpool(_record, kind, reference, title, details)
    except Exception as error:  # noqa: BLE001
        logger.error("Staff notification not recorded", extra={"reference": reference, "error_type": type(error).__name__})
        return
    from app.services import email_templates as templates

    facts = await run_in_threadpool(_staff_facts, reference)
    on_hold = kind in _HOLDS
    email = templates.staff_alert(templates.StaffAlert(
        title=titles.get(kind, "Booking"), reference=reference, passenger=passenger, route=facts.get("route") or route,
        travel_date=facts.get("travel_date"), flight=facts.get("flight"), booked_by=facts.get("booked_by"), provider=facts.get("provider"),
        fare=facts.get("fare") or (details["fare"] if fare_minor is not None else None), pnr=pnr, hold_expires_at=hold_expires_at, note=note,
        badge=_BADGES.get(kind), heading=f"New booking on hold: {reference}" if on_hold else None,
        intro="Customer must pay before the hold expires. Follow up if payment is not received." if on_hold else None))
    if await run_in_threadpool(_send_email, email.subject, email.text, email.html):
        try:
            await run_in_threadpool(_mark_emailed, notification_id)
        except Exception:  # noqa: BLE001
            pass


def _send_email_reporting(subject: str, body: str, html: str | None = None) -> tuple[bool, str]:
    """Send through SES; (sent, why not). Every skip or refusal is logged in words, so a missing SES setup is visible."""
    if not settings.notify_email_enabled:
        return False, "skipped: NOTIFY_EMAIL_ENABLED is off"
    if not email_on():
        return False, "skipped: email is off in System > Settings"
    if not recipients():
        return False, "skipped: no NOTIFY_EMAILS recipients"
    try:
        import boto3

        boto3.client("ses", region_name=settings.ses_region).send_email(
            Source=settings.notify_email_from, Destination={"ToAddresses": recipients()}, Message=_message(subject, body, html))
        return True, "sent"
    except Exception as error:  # noqa: BLE001 - email never blocks or changes a booking
        code = getattr(error, "response", {}).get("Error", {}).get("Code") if hasattr(error, "response") else None
        if code == "MessageRejected":
            return False, "refused by SES (MessageRejected: the sender address or domain isn't verified yet)"
        return False, f"failed ({code or type(error).__name__})"


async def red_alert(kind: str, *, reference: str, subject: str, lines: list[str], details: dict[str, Any]) -> None:
    """An urgent alert: recorded in the admin first (always works), then emailed when SES is set up. Never raises."""
    try:
        notification_id = await run_in_threadpool(_record, kind, reference, subject, {**details, "urgent": True})
    except Exception as error:  # noqa: BLE001
        logger.error("Red alert not recorded", extra={"reference": reference, "error_type": type(error).__name__})
        return
    from datetime import datetime as _dt

    from app.services import email_templates as templates

    expires = details.get("hold_expires_at")
    alert = templates.StaffAlert(
        title=subject, reference=reference, passenger=details.get("passenger"), route=details.get("route"), travel_date=details.get("travel_date"),
        pnr=details.get("pnr"), hold_expires_at=_dt.fromisoformat(expires) if isinstance(expires, str) else expires, amount=details.get("amount"),
        payfast_transaction_id=details.get("payfast_transaction_id"), supplier=details.get("supplier"), hold_status=details.get("hold_status"),
        reason=details.get("reason"), action=(lines[-1] if lines and lines[-1] else None))
    email = templates.staff_red_alert(alert)
    sent, why = await run_in_threadpool(_send_email_reporting, email.subject, email.text, email.html)
    if sent:
        try:
            await run_in_threadpool(_mark_emailed, notification_id)
        except Exception:  # noqa: BLE001
            pass
    else:
        logger.warning(f"Red alert email not sent ({why}); the alert is in the admin under Notifications > Booking alerts",
                       extra={"reference": reference, "kind": kind})


def recent(limit: int = 50) -> list[dict[str, Any]]:
    with agencies.application_engine().begin() as connection:
        rows = connection.execute(
            # The booking's flights come along for the airline logo on each alert (#75).
            text("SELECT n.id, n.kind, n.reference, n.title, n.details, n.emailed, n.created_at, b.itinerary"
                 " FROM admin_notifications n LEFT JOIN bookings b ON b.reference = n.reference"
                 " ORDER BY n.created_at DESC LIMIT :l"),
            {"l": max(1, min(limit, 200))},
        ).mappings().all()
    return [dict(row) for row in rows]


async def contact_message(*, name: str, email: str | None, phone: str | None, message: str) -> None:
    """gateway#114: a message from the website's Contact page. Recorded in the admin (Notifications) first, then emailed to
    the team as plain text when SES is set up. Raises only when it can't be recorded (the sender is told to try again);
    the text is never logged."""
    one_line = " ".join(name.split())[:80]
    title = f"Website message from {one_line}"
    details = {"name": one_line, "email": email, "phone": phone, "message": message}
    notification_id = await run_in_threadpool(_record, "contact_message", None, title, details)
    body = "\n".join([title, "", f"Name: {one_line}", f"Email: {email or '—'}", f"Mobile: {phone or '—'}", "", message, "",
                      "Reply to the customer directly; this message is also in the admin under Notifications."])
    if await run_in_threadpool(_send_email, title, body, None):
        try:
            await run_in_threadpool(_mark_emailed, notification_id)
        except Exception:  # noqa: BLE001
            pass


async def agency_application(*, agency_id: str, agency_name: str, contact_name: str, contact_email: str, contact_phone: str) -> None:
    """A Travel Partner has applied: recorded in the admin (Notifications) first, then emailed to the team, so the request
    can't be missed. Never raises: the application is already saved. The team's own email list and switch apply
    (System > Settings); only what the applicant typed on the sign-up form is included."""
    one_line = " ".join(agency_name.split())[:80]
    title = f"New Travel Partner application: {one_line}"
    details = {"agency_id": agency_id, "agency_name": one_line, "contact_name": " ".join(contact_name.split())[:80],
               "contact_email": contact_email, "contact_phone": contact_phone}
    try:
        notification_id = await run_in_threadpool(_record, "agency_application", None, title, details)
    except Exception as error:  # noqa: BLE001
        logger.error("Agency application notification not recorded", extra={"agency_id": agency_id, "error_type": type(error).__name__})
        return
    body = "\n".join([title, "", f"Agency: {one_line}", f"Contact: {details['contact_name']}", f"Email: {contact_email}",
                      f"Mobile: {contact_phone}", "", "Review it in the admin under Agencies > Pending requests, then approve or reject it.",
                      "The applicant cannot sign in until a super admin approves."])
    sent, why = await run_in_threadpool(_send_email_reporting, title, body, None)
    if sent:
        try:
            await run_in_threadpool(_mark_emailed, notification_id)
        except Exception:  # noqa: BLE001
            pass
    else:
        logger.warning(f"Agency application email not sent ({why}); it is in the admin under Notifications",
                       extra={"agency_id": agency_id})


async def agency_deposit_submitted(*, deposit_id: str, agency_name: str, amount_minor: int, reference: str) -> None:
    """An agency sent a deposit receipt (frontend issue 381): recorded in the admin (Notifications), then emailed to the team
    (their list and switch apply). Never raises: the deposit is already saved. Only the agency, amount and reference are included."""
    one_line = " ".join(agency_name.split())[:80]
    title = f"Agency deposit to check: {one_line}, {_money(amount_minor, 'PKR')}"
    details = {"deposit_id": deposit_id, "agency_name": one_line, "amount": _money(amount_minor, "PKR"), "reference": reference}
    try:
        notification_id = await run_in_threadpool(_record, "agency_deposit", None, title, details)
    except Exception as error:  # noqa: BLE001
        logger.error("Agency deposit notification not recorded", extra={"deposit_id": deposit_id, "error_type": type(error).__name__})
        return
    body = "\n".join([title, "", f"Agency: {one_line}", f"Amount: {details['amount']}", f"Reference: {reference}", "",
                      "Check the receipt in Finance > Deposits, then approve or reject it."])
    sent, why = await run_in_threadpool(_send_email_reporting, title, body, None)
    if sent:
        try:
            await run_in_threadpool(_mark_emailed, notification_id)
        except Exception:  # noqa: BLE001
            pass
    else:
        logger.warning(f"Agency deposit email not sent ({why}); it is in the admin under Notifications", extra={"deposit_id": deposit_id})


def _send_to_one(to: str, subject: str, body: str) -> bool:
    """One plain-text email to one address through SES. Off unless NOTIFY_EMAIL_ENABLED is on; never raises."""
    if not settings.notify_email_enabled or not to:
        return False
    try:
        import boto3

        boto3.client("ses", region_name=settings.ses_region).send_email(
            Source=settings.notify_email_from, Destination={"ToAddresses": [to]}, Message=_message(subject, body, None))
        return True
    except Exception as error:  # noqa: BLE001 - email never changes a deposit
        logger.warning("Agency email not sent", extra={"error_type": type(error).__name__})
        return False


async def agency_deposit_reviewed(*, to: str | None, approved: bool, amount_minor: int, reference: str, reason: str | None) -> bool:
    """Tell the person who submitted a deposit that Finance approved or rejected it. Never raises."""
    if not to:
        return False
    amount = _money(amount_minor, "PKR")
    if approved:
        subject = f"Travelian: your deposit of {amount} was approved"
        body = f"Your deposit of {amount} (reference {reference}) was approved and added to your agency wallet."
    else:
        subject = f"Travelian: your deposit of {amount} was not approved"
        body = (f"Your deposit of {amount} (reference {reference}) was not approved.\n\nReason: {reason or '-'}\n\n"
                "Nothing was added to your wallet. You can submit the deposit again with the right details.")
    return await run_in_threadpool(_send_to_one, to, subject, body)


def _agency_owner_emails(agency_id: str) -> list[str]:
    with agencies.application_engine().begin() as connection:
        return list(connection.execute(
            text("SELECT u.email FROM agency_cognito_assignments x JOIN users u ON u.id=x.user_id"
                 " WHERE x.agency_id=:a AND u.role_id=2 AND u.active AND u.email IS NOT NULL"), {"a": agency_id}).scalars())


async def agency_wallet_payment(*, agency_id: str, reference: str, amount_minor: int, balance_minor: int) -> None:
    """travelian#383: tell the agency owner money left the wallet. Never raises: the payment is already made."""
    if is_test_reference(reference):  # travelian#380: no money left the wallet
        return
    try:
        owners = await run_in_threadpool(_agency_owner_emails, agency_id)
    except Exception as error:  # noqa: BLE001
        logger.warning("Wallet payment alert not sent", extra={"agency_id": agency_id, "error_type": type(error).__name__})
        return
    amount = _money(amount_minor, "PKR")
    body = "\n".join([f"{amount} was paid from your Travelian agency wallet.", "", f"Booking: {reference}",
                      f"Balance now: {_money(balance_minor, 'PKR')}", "",
                      "If nobody in your agency made this payment, contact Travelian now."])
    for to in owners:
        await run_in_threadpool(_send_to_one, to, f"Travelian: {amount} paid from your wallet", body)
