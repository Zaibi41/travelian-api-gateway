"""Logs > Jobs: the gateway's background jobs, their last run and Run now."""

from __future__ import annotations

import logging
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from time import monotonic
from typing import Awaitable, Callable

from starlette.concurrency import run_in_threadpool

from app.core.config import settings

logger = logging.getLogger(__name__)
#: Jobs that run every few seconds write an unchanged result at most this often.
WRITE_SECONDS = 60.0
_written: dict[str, tuple[bool, float]] = {}


@dataclass(frozen=True)
class Job:
    id: str
    name: str
    every_seconds: Callable[[], float]
    run: Callable[[], Awaitable[str | None]]


async def _balances() -> str | None:
    from app.db import finance
    from app.services import supplier_wallets

    if not (settings.southair_base_url and settings.southair_username):
        return "Southair isn't set up"
    await supplier_wallets.refresh_southair(finance.SYSTEM)
    return None


async def _reminders() -> str | None:
    from app.services import journey_reminders

    return await journey_reminders.run_once()


async def _follow_ups() -> str | None:
    from app.services import follow_up_reminders

    return await follow_up_reminders.run_once()


def _every_follow_ups() -> float:
    from app.services.follow_up_reminders import INTERVAL_SECONDS

    return INTERVAL_SECONDS


async def _expiry() -> str | None:
    from app.services import group_hold_expiry

    await group_hold_expiry.run_once()
    return None


async def _recovery() -> str | None:
    from app.services import flight_payments

    await flight_payments.recover()
    return None


def _every_balances() -> float:
    from app.services.supplier_wallets import BALANCE_INTERVAL_SECONDS

    return BALANCE_INTERVAL_SECONDS


def _every_reminders() -> float:
    from app.services.journey_reminders import INTERVAL_SECONDS

    return INTERVAL_SECONDS


async def _ticket_deadlines() -> str | None:
    from app.services import ticket_deadlines

    return await ticket_deadlines.run_once()


def _every_ticket_deadlines() -> float:
    from app.services.ticket_deadlines import INTERVAL_SECONDS

    return INTERVAL_SECONDS


async def _alfalah_recheck() -> str | None:
    from app.services import public_booking

    return await public_booking.recheck_alfalah_orders()


async def _supplier_health() -> str | None:
    from app.services import supplier_health_check

    return await supplier_health_check.run_once()


def _every_supplier_health() -> float:
    from app.services.supplier_health_check import INTERVAL_SECONDS

    return INTERVAL_SECONDS


def _every_recovery() -> float:
    from app.services.flight_payments import RECOVERY_INTERVAL_SECONDS

    return RECOVERY_INTERVAL_SECONDS


JOBS = {job.id: job for job in (
    Job("supplier_balances", "Supplier balance check", _every_balances, _balances),
    Job("journey_reminders", "Safe journey reminders", _every_reminders, _reminders),
    Job("hold_expiry", "Hold expiry and seat release", lambda: settings.group_hold_job_interval_seconds, _expiry),
    Job("flight_issuance", "Paid flights not yet issued", _every_recovery, _recovery),
    Job("alfalah_recheck", "Bank Alfalah open payments", lambda: settings.alfalah_recheck_interval_seconds, _alfalah_recheck),
    Job("ticket_deadlines", "Ticketing deadline alerts", _every_ticket_deadlines, _ticket_deadlines),
    Job("supplier_health", "Failing group supplier check", _every_supplier_health, _supplier_health),
    Job("follow_up_reminders", "Customer board follow-up reminders", _every_follow_ups, _follow_ups),
)}


def message_of(error: BaseException) -> str:
    """Plain words when the error has them; otherwise only its type (an exception's text can hold anything)."""
    text = getattr(error, "message", None)
    return text if isinstance(text, str) and text else f"Failed ({type(error).__name__})"


async def finished(job_id: str, ok: bool, message: str | None = None, *, force: bool = False) -> None:
    """Record a run. Never raises."""
    last = _written.get(job_id)
    if not force and last and last[0] == ok and monotonic() - last[1] < WRITE_SECONDS:
        return
    _written[job_id] = (ok, monotonic())
    now = datetime.now(timezone.utc)
    try:
        from app.db import system_settings as store

        await run_in_threadpool(store.record_job, job_id, now, ok, message, now + timedelta(seconds=JOBS[job_id].every_seconds()))
    except Exception as error:  # noqa: BLE001 - the job itself must go on
        logger.info("Job run not recorded", extra={"exception_type": type(error).__name__})


async def run_now(job_id: str) -> bool:
    try:
        message = await JOBS[job_id].run()
    except Exception as error:  # noqa: BLE001 - the result says it failed
        logger.warning("Job failed", extra={"error_type": type(error).__name__})
        await finished(job_id, False, message_of(error), force=True)
        return False
    await finished(job_id, True, message, force=True)
    return True
