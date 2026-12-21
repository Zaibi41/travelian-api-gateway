"""Failing group suppliers are asked again (travelian#388).

A supplier is emailed as failing when an answer arrives after it has failed for SUPPLIER_FAILING_ALERT_MINUTES, and as
working again when it next answers. Flight suppliers are called often enough for that; group inventory is read only when
someone searches, so the Dashboard could say Failing while no email had gone. This job reads a failing group supplier's
inventory again (read-only: no booking or hold call) until it answers. Healthy suppliers are never called.
"""

from __future__ import annotations

import asyncio
import logging
from datetime import datetime, timedelta, timezone

from starlette.concurrency import run_in_threadpool

from app.core.test_provider import TEST_PROVIDER
from app.core.config import settings
from app.db import suppliers as store
from app.services import group_ticketing, jobs, suppliers
from app.services.vendor_fanout import gather_vendor_calls

logger = logging.getLogger(__name__)
INTERVAL_SECONDS = 60
#: Once the failing email has gone, ask less often (a wrong password is not retried every minute).
AFTER_ALERT = timedelta(minutes=5)


def _due(row: dict | None, now: datetime) -> bool:
    """Failing, or working again with that email still unsent."""
    if row is None or (row["ok"] and row["alerted_at"] is None):
        return False
    return row["ok"] or row["alerted_at"] is None or now - row["checked_at"] >= AFTER_ALERT


async def run_once(now: datetime | None = None) -> str:
    if settings.supplier_failing_alert_minutes <= 0:
        return "API alerts are off"
    now = now or datetime.now(timezone.utc)
    stored = await suppliers.current()
    health = await run_in_threadpool(store.health)
    vendors = [(name, call) for name, call in group_ticketing.get_group_inventory_vendors()
               if name != TEST_PROVIDER and stored.get(name, {}).get("enabled", True) and _due(health.get(name), now)]
    if not vendors:
        return "Nothing to check"
    _, _, outcomes = await gather_vendor_calls(vendors, allow_empty_result=True)
    for outcome in outcomes:
        await run_in_threadpool(suppliers.record_now, outcome.vendor, outcome.status == "success", outcome.error_code)
    failing = sum(outcome.status != "success" for outcome in outcomes)
    return f"{len(outcomes)} checked, {failing} failing"


async def run_forever(stop: asyncio.Event) -> None:
    while not stop.is_set():
        try:
            await jobs.finished("supplier_health", True, await run_once())
        except asyncio.CancelledError:
            raise
        except Exception as error:  # noqa: BLE001 - the job must outlive one bad pass
            logger.warning("Supplier health check failed", extra={"error_type": type(error).__name__})
            await jobs.finished("supplier_health", False, jobs.message_of(error))
        try:
            await asyncio.wait_for(stop.wait(), timeout=INTERVAL_SECONDS)
        except asyncio.TimeoutError:
            continue
