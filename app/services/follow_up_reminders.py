"""Customer board follow-up reminders (travelian#474): on a card's follow-up date the person who added it gets one email,
from 09:00 Pakistan time. It names the customer and the stage only (no phone, email or note). The customer is never
messaged automatically. Nothing is marked while email is off, so it goes once email is on."""

from __future__ import annotations

import asyncio
import logging
from datetime import datetime
from zoneinfo import ZoneInfo

from starlette.concurrency import run_in_threadpool

from app.core.config import settings
from app.db import customer_board as store
from app.services import jobs, notifications

logger = logging.getLogger(__name__)
INTERVAL_SECONDS = 15 * 60
SEND_FROM_HOUR = 9


async def run_once(now: datetime | None = None) -> str:
    if not notifications.email_on():
        return "Email is off"
    now = now or datetime.now(ZoneInfo(settings.dashboard_timezone))
    if now.hour < SEND_FROM_HOUR:
        return "Waiting for 09:00"
    due = await run_in_threadpool(store.claim_due_follow_ups, now.date())
    sent = 0
    for card in due:
        name = " ".join(card["customer_name"].split())
        body = "\n".join([f"Follow up with {name} today.", "", f"Stage: {card['stage'].title()}",
                          f"Follow-up date: {card['follow_up_on']:%d %b %Y}", "", "Open the customer board in Travelian to update it."])
        sent += await run_in_threadpool(notifications._send_to_one, card["to_email"], f"Follow up: {name}", body)
    return f"{sent} sent" + (f", {len(due) - sent} not sent" if len(due) > sent else "")


async def run_forever(stop: asyncio.Event) -> None:
    while not stop.is_set():
        try:
            await jobs.finished("follow_up_reminders", True, await run_once())
        except asyncio.CancelledError:
            raise
        except Exception as error:  # noqa: BLE001 - the job must outlive one bad pass
            logger.warning("Follow-up reminders pass failed", extra={"error_type": type(error).__name__})
            await jobs.finished("follow_up_reminders", False, jobs.message_of(error))
        try:
            await asyncio.wait_for(stop.wait(), timeout=INTERVAL_SECONDS)
        except asyncio.TimeoutError:
            continue
