"""System > Settings (notifications) and Logs > Errors, Jobs (migration 0047). Super Admin only: errors can name suppliers."""

from __future__ import annotations

from datetime import date, datetime
from typing import Annotated, Literal

from fastapi import APIRouter, Depends, HTTPException, Path, Query
from pydantic import BaseModel, ConfigDict, Field, field_validator
from sqlalchemy.exc import SQLAlchemyError
from starlette.concurrency import run_in_threadpool
import re

from app.core.config import settings
from app.core.field_visibility import BackOfficeUser, require_super_admin
from app.api.routes.finance import day_range
from app.db import system_settings as store
from app.services import customer_emails, email_templates, jobs, notification_settings, notifications

router = APIRouter(prefix="/admin/system", tags=["admin system"],
                   responses={401: {}, 403: {"description": "Super Admin only."}, 503: {"description": "Not available."}})
SuperAdmin = Annotated[BackOfficeUser, Depends(require_super_admin)]
_EMAIL = re.compile(r"[A-Za-z0-9._%+-]+@[A-Za-z0-9-]+(\.[A-Za-z0-9-]+)+")


class NotificationSettings(BaseModel):
    emails: list[str] = Field(description="Where staff alerts are emailed.")
    email_enabled: bool
    email_ready: bool = Field(description="Email is switched on on the server (Amazon SES). Off: nothing is emailed whatever is saved here.")
    reminder_enabled: bool
    reminder_hours: int
    reminder_text: str = Field(description="The message, or the built-in one when none was saved.")
    reminder_placeholders: list[str]
    updated_at: datetime | None = None


class NotificationSettingsInput(BaseModel):
    model_config = ConfigDict(extra="forbid")
    emails: list[str] = Field(max_length=10)
    email_enabled: bool
    reminder_enabled: bool
    reminder_hours: int = Field(ge=1, le=168)
    reminder_text: str = Field(max_length=1000)

    @field_validator("emails")
    @classmethod
    def addresses(cls, value: list[str]) -> list[str]:
        cleaned: list[str] = []
        for address in value:
            address = address.strip()
            if not address:
                continue
            if len(address) > 254 or not _EMAIL.fullmatch(address):
                raise ValueError(f"{address[:60]} isn't a valid email address.")
            if address.lower() not in [a.lower() for a in cleaned]:
                cleaned.append(address)
        return cleaned


class TestEmailResult(BaseModel):
    sent: bool
    message: str


class ErrorEvent(BaseModel):
    id: int
    at: datetime
    area: Literal["search", "booking", "payment", "supplier"]
    message: str
    booking_reference: str | None = None
    detail: str | None = None


class ErrorEvents(BaseModel):
    items: list[ErrorEvent]
    total: int


class JobView(BaseModel):
    id: str
    name: str
    last_run_at: datetime | None = None
    ok: bool | None = None
    message: str | None = None
    next_run_at: datetime | None = None


class JobList(BaseModel):
    jobs: list[JobView]
    failed: int = Field(description="How many jobs' last run failed (the red dot on the menu).")


def _settings() -> NotificationSettings:
    saved = store.notification_settings()
    current = saved or notification_settings.defaults()
    return NotificationSettings(emails=current["emails"], email_enabled=current["email_enabled"], email_ready=settings.notify_email_enabled,
                                reminder_enabled=current["reminder_enabled"], reminder_hours=current["reminder_hours"],
                                reminder_text=current["reminder_text"] or notification_settings.DEFAULT_TEXT,
                                reminder_placeholders=list(notification_settings.PLACEHOLDERS), updated_at=saved["updated_at"] if saved else None)


async def _run(function, *args):
    try:
        return await run_in_threadpool(function, *args)
    except SQLAlchemyError:
        raise HTTPException(503, "Not available right now. Nothing was changed.") from None


@router.get("/notifications", response_model=NotificationSettings)
async def get_notification_settings(_: SuperAdmin) -> NotificationSettings:
    return await _run(_settings)


@router.put("/notifications", response_model=NotificationSettings, responses={422: {}})
async def save_notification_settings(body: NotificationSettingsInput, viewer: SuperAdmin) -> NotificationSettings:
    if body.email_enabled and not body.emails:
        raise HTTPException(422, "Add at least one email address, or turn email off.")
    text = body.reminder_text.replace("\r\n", "\n").strip()
    values = {**body.model_dump(), "reminder_text": None if text in ("", notification_settings.DEFAULT_TEXT) else text}
    await _run(store.save_notification_settings, viewer, values, notification_settings.defaults())
    notification_settings.forget()
    return await _run(_settings)


@router.post("/notifications/test-email", response_model=TestEmailResult, responses={409: {}})
async def send_test_email(viewer: SuperAdmin) -> TestEmailResult:
    """Sends a short test to the saved addresses. Goes through the same path as a real alert."""
    addresses = await run_in_threadpool(notifications.recipients)
    if not addresses:
        raise HTTPException(409, "Save at least one email address first.")
    email = email_templates.test_email()
    results = [await run_in_threadpool(customer_emails.ses_send, address, email) for address in addresses]
    await _run(store.log_action, viewer, "test_email_sent", "notifications", {"sent": sum(ok for ok, _ in results), "of": len(results)})
    failed = [reason for ok, reason in results if not ok]
    if not failed:
        return TestEmailResult(sent=True, message=f"Test email sent to {len(results)} {'address' if len(results) == 1 else 'addresses'}.")
    return TestEmailResult(sent=False, message=f"{len(failed)} of {len(results)} not sent: {failed[0]}")


@router.get("/errors", response_model=ErrorEvents)
async def list_errors(_: SuperAdmin, area: Literal["search", "booking", "payment", "supplier"] | None = None,
                      date_from: date | None = None, date_to: date | None = None,
                      limit: int = Query(50, ge=1, le=200), offset: int = Query(0, ge=0)) -> ErrorEvents:
    """Newest first, kept for 90 days. Dates are whole days in Pakistan time."""
    start, end = day_range(date_from, date_to)
    items, total = await _run(lambda: store.errors(area=area, start=start, end=end, limit=limit, offset=offset))
    return ErrorEvents(items=[ErrorEvent(**item) for item in items], total=total)


def _jobs() -> JobList:
    runs = store.job_runs()
    views = [JobView(id=job.id, name=job.name, **({k: runs[job.id][k] for k in ("last_run_at", "ok", "message", "next_run_at")} if job.id in runs else {}))
             for job in jobs.JOBS.values()]
    return JobList(jobs=views, failed=sum(1 for view in views if view.ok is False))


@router.get("/jobs", response_model=JobList)
async def list_jobs(_: SuperAdmin) -> JobList:
    return await _run(_jobs)


@router.post("/jobs/{job_id}/run", response_model=JobList, responses={404: {}})
async def run_job(viewer: SuperAdmin, job_id: Annotated[str, Path(max_length=40)]) -> JobList:
    """Runs the job once, now. Its result is in the answer."""
    if job_id not in jobs.JOBS:
        raise HTTPException(404, "No such job.")
    await _run(store.log_action, viewer, "job_run_now", job_id)
    await jobs.run_now(job_id)
    return await _run(_jobs)


# ---------- hotel exchange rate (gateway#97) ----------

class HotelExchangeRate(BaseModel):
    usd_to_pkr: str | None = Field(None, description='Rs for one US dollar, e.g. "280.50". None: not set, so hotel rates stay in USD and '
                                                     "can't be booked.")
    updated_at: datetime | None = None
    supplier_prices_in: str = Field(description="The currency the hotel supplier prices in (RATEHAWK_CURRENCY).")


class HotelExchangeRateInput(BaseModel):
    usd_to_pkr: str = Field(pattern=r"^\d{1,4}(\.\d{1,4})?$", description="Rs for one US dollar, up to 4 decimals.")

    @field_validator("usd_to_pkr")
    @classmethod
    def sensible(cls, value: str) -> str:
        from decimal import Decimal

        if not Decimal("50") <= Decimal(value) <= Decimal("2000"):
            raise ValueError("Enter the rate as Rs for one US dollar, between 50 and 2000.")
        return value


def _hotel_rate() -> HotelExchangeRate:
    from app.db import hotel_bookings

    row = hotel_bookings.rate_row()
    return HotelExchangeRate(usd_to_pkr=f"{row['usd_to_pkr']:.4f}".rstrip("0").rstrip(".") if row else None,
                             updated_at=row["updated_at"] if row else None, supplier_prices_in=settings.ratehawk_currency)


@router.get("/hotel-exchange-rate", response_model=HotelExchangeRate)
async def get_hotel_exchange_rate(_: SuperAdmin) -> HotelExchangeRate:
    """The USD to PKR rate hotel prices are converted with (Rs, rounded up to a whole rupee, plus the hotel markup)."""
    return await _run(_hotel_rate)


@router.put("/hotel-exchange-rate", response_model=HotelExchangeRate, responses={422: {}})
async def save_hotel_exchange_rate(body: HotelExchangeRateInput, viewer: SuperAdmin) -> HotelExchangeRate:
    """Set the rate. New searches use it at once; prices already checked keep the rate they were checked with. Audited."""
    from decimal import Decimal

    from app.db import hotel_bookings

    await _run(hotel_bookings.save_usd_to_pkr, viewer, Decimal(body.usd_to_pkr))
    return await _run(_hotel_rate)


# ---------- PayFast payment test (Rs 10) ----------

class PaymentTestInput(BaseModel):
    model_config = ConfigDict(extra="forbid")
    product: Literal["group", "hotel"] = Field(description="Which website booking the test stands for. The amount is always Rs 10.")


class PaymentTestCreated(BaseModel):
    reference: str
    amount_minor: int = Field(description="Always 1000 (Rs 10), before the card fee.")
    pay_url: str = Field(description="The website page that pays it through the live checkout. Valid 24 hours; keep it private.")


@router.post("/payment-test", response_model=PaymentTestCreated, status_code=201)
async def create_payment_test(body: PaymentTestInput, viewer: SuperAdmin) -> PaymentTestCreated:
    """A Rs 10 test booking, marked test, to pay through the real website checkout (PayFast). Nothing is held, booked or
    issued at a supplier, before or after payment; the payment is recorded on the booking like any other. Audited."""
    from urllib.parse import quote

    from app.db import payment_tests, public_bookings

    token, token_hash = public_bookings.new_token()
    reference = await _run(payment_tests.create, body.product, viewer.user_id, token_hash)
    return PaymentTestCreated(reference=reference, amount_minor=payment_tests.AMOUNT_MINOR,
                              pay_url=f"{settings.public_site_url}/payment/test?ref={quote(reference)}&token={quote(token)}")
