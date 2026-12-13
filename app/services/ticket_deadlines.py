"""Ticketing deadline alerts (travelian#317): an on-hold Ticket Sale Entry alerts staff 2 hours before its ticketing deadline,
once per deadline, in the admin (Notifications) and by email when email is set up. Checked every 15 minutes.

Notifications are seen by all back-office staff: no supplier names or amounts here (field visibility).
"""

from __future__ import annotations

import asyncio
import logging
from datetime import datetime, timedelta, timezone

from starlette.concurrency import run_in_threadpool

from app.db import finance_ops as ops
from app.services import jobs

logger = logging.getLogger(__name__)
INTERVAL_SECONDS = 15 * 60
ALERT_BEFORE = timedelta(hours=2)
KIND = "ticket_deadline"


def _when(deadline: datetime) -> str:
    return deadline.astimezone(ops.PKT).strftime("%d %b %Y, %H:%M") + " PKT"


async def _alert(due: ops.DueDeadline, now: datetime) -> None:
    from app.services import notifications

    passed = due.deadline <= now
    title = f"Ticketing deadline {'passed' if passed else 'in under 2 hours'}: Ticket Sale Entry #{due.number}"
    note = "Issue the ticket or release the hold (Finance > Ticket Sale Entry)."
    details = {"passenger": due.passenger_name, "route": due.route, "pnr": due.pnr, "hold_expires_at": due.deadline.isoformat(),
               "note": note, "ticket_sale_number": due.number}
    notification_id = await run_in_threadpool(notifications._record, KIND, f"TSE-{due.number}", title, details)
    body = "\n".join([title, "", f"Passenger: {due.passenger_name}", f"Route: {due.route or '—'}", f"PNR: {due.pnr or '—'}",
                      f"Ticketing deadline: {_when(due.deadline)}", "", note])
    if await run_in_threadpool(notifications._send_email, title, body, None):
        try:
            await run_in_threadpool(notifications._mark_emailed, notification_id)
        except Exception:  # noqa: BLE001
            pass


async def run_once(now: datetime | None = None) -> str:
    now = now or datetime.now(timezone.utc)
    due = await run_in_threadpool(ops.claim_due_deadlines, now, ALERT_BEFORE)
    failed = 0
    for item in due:
        try:
            await _alert(item, now)
        except Exception as error:  # noqa: BLE001 - one entry never stops the others
            failed += 1
            logger.warning("Ticketing deadline alert not recorded", extra={"ticket_sale_number": item.number, "error_type": type(error).__name__})
    return f"{len(due) - failed} alerted" + (f", {failed} failed" if failed else "")


async def run_forever(stop: asyncio.Event) -> None:
    while not stop.is_set():
        try:
            await jobs.finished("ticket_deadlines", True, await run_once())
        except asyncio.CancelledError:
            raise
        except Exception as error:  # noqa: BLE001 - the job must outlive one bad pass
            logger.warning("Ticketing deadline pass failed", extra={"error_type": type(error).__name__})
            await jobs.finished("ticket_deadlines", False, jobs.message_of(error))
        try:
            await asyncio.wait_for(stop.wait(), timeout=INTERVAL_SECONDS)
        except asyncio.TimeoutError:
            continue
