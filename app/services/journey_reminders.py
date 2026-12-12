"""Safe journey reminders: one email per booking and departure, X hours before the flight (System > Settings). Off until
switched on there. The customer's email is used once per booking (its passengers are named together)."""

from __future__ import annotations

import asyncio
import logging
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

from starlette.concurrency import run_in_threadpool

from app.core.config import settings
from app.db import agencies, system_settings as store
from app.db.supplier_bookings import _event
from app.services import customer_emails, email_templates, jobs, notification_settings

logger = logging.getLogger(__name__)
INTERVAL_SECONDS = 15 * 60
#: A flight that left the previous airport within this many hours continues the same journey (a connection).
CONNECTION_HOURS = 24


def _local(value: object) -> datetime | None:
    try:
        return datetime.fromisoformat(str(value)[:16])
    except (TypeError, ValueError):
        return None


def due_legs(itinerary: list, now: datetime, hours: int) -> list[dict]:
    """The first leg of each journey (connections aren't reminded again) that leaves within `hours` and hasn't left.
    Departure times are local; they are read in the gateway's time zone."""
    legs = [leg for leg in itinerary or [] if isinstance(leg, dict) and _local(leg.get("departure_local"))]
    due, previous = [], None
    for leg in legs:
        leaves = _local(leg["departure_local"])
        arrived = _local(previous.get("arrival_local")) if previous else None
        connecting = arrived is not None and previous.get("destination") == leg.get("origin") and leaves - arrived < timedelta(hours=CONNECTION_HOURS)
        previous = leg
        if connecting:
            continue
        if now < leaves.replace(tzinfo=now.tzinfo) <= now + timedelta(hours=hours):
            due.append(leg)
    return due


def message(template: str | None, names: list[str], leg: dict) -> str:
    values = {"[Passenger Name]": ", ".join(names) or "Traveler", "[Flight No.]": leg.get("flight_number") or "—",
              "[Origin]": leg.get("origin") or "—", "[Destination]": leg.get("destination") or "—",
              "[Date/Time]": customer_emails._when(leg.get("departure_local")) or "—"}
    text = template or notification_settings.DEFAULT_TEXT
    for placeholder, value in values.items():
        text = text.replace(placeholder, str(value))
    return text


def _send(booking: dict, leg: dict, template: str | None) -> bool:
    facts = customer_emails._facts(booking["reference"])
    if not facts or not facts.get("c_email"):
        return False
    email = email_templates.journey_reminder(booking["reference"], message(template, [name for name, _ in facts["travelers"]], leg))
    sent, reason = customer_emails.ses_send(facts["c_email"], email)
    with agencies.application_engine().begin() as connection:
        _event(connection, booking["id"], None, "journey_reminder_sent" if sent else "journey_reminder_not_sent",
               {"to": customer_emails._masked(facts["c_email"]), **({} if sent else {"reason": reason})})
    return sent


async def run_once(now: datetime | None = None) -> str | None:
    current = await run_in_threadpool(notification_settings.current)
    if not current["reminder_enabled"]:
        return "Reminders are off"
    if not settings.notify_email_enabled:
        return "Email isn't switched on on the server"
    now = now or datetime.now(ZoneInfo(settings.dashboard_timezone))
    sent = failed = 0
    for booking in await run_in_threadpool(store.reminder_candidates, now.date()):
        for leg in due_legs(booking["itinerary"], now, current["reminder_hours"]):
            departure = str(leg["departure_local"])[:16]
            if not await run_in_threadpool(store.claim_reminder, booking["id"], departure):
                continue
            ok = False
            try:
                ok = await run_in_threadpool(_send, booking, leg, current["reminder_text"])
            except Exception as error:  # noqa: BLE001 - one booking never stops the others
                logger.warning("Journey reminder not sent", extra={"reference": booking["reference"], "error_type": type(error).__name__})
            await run_in_threadpool(store.finish_reminder, booking["id"], departure, ok)
            sent, failed = sent + ok, failed + (not ok)
    if failed:
        return f"{sent} sent, {failed} not sent"
    return f"{sent} sent"


async def run_forever(stop: asyncio.Event) -> None:
    while not stop.is_set():
        try:
            await jobs.finished("journey_reminders", True, await run_once())
        except asyncio.CancelledError:
            raise
        except Exception as error:  # noqa: BLE001 - the job must outlive one bad pass
            logger.warning("Journey reminders pass failed", extra={"error_type": type(error).__name__})
            await jobs.finished("journey_reminders", False, jobs.message_of(error))
        try:
            await asyncio.wait_for(stop.wait(), timeout=INTERVAL_SECONDS)
        except asyncio.TimeoutError:
            continue
