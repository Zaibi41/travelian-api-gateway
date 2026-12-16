"""An agency's sales report: its own bookings by day and product between two dates (Pakistan time).

Agency owner and staff, own agency only. Sold = what the agency was charged for bookings not cancelled or expired. Never cost,
margin, profit or supplier names."""

from collections import defaultdict
from datetime import date, datetime
from typing import Annotated, Literal
from zoneinfo import ZoneInfo

from fastapi import APIRouter, HTTPException, Query
from fastapi.concurrency import run_in_threadpool
from pydantic import BaseModel

from app.api.routes.agency_dashboard import Viewer, _read_bookings
from app.core.config import settings

router = APIRouter(prefix="/agency/reports", tags=["agency reports"],
                   responses={403: {"description": "Not an agency user with an active agency."}})

Product = Literal["flight", "group", "hotel"]
CLOSED = ("cancelled", "expired")


class SalesRow(BaseModel):
    day: date
    product: str
    bookings: int
    sold_minor: int


class SalesReport(BaseModel):
    date_from: date
    date_to: date
    currency: Literal["PKR"] = "PKR"
    bookings: int
    sold_minor: int
    cancelled: int
    rows: list[SalesRow]


@router.get("/sales", response_model=SalesReport)
async def sales_report(viewer: Viewer, date_from: date, date_to: date, product: Annotated[Product | None, Query()] = None):
    if date_to < date_from:
        raise HTTPException(422, "The end date is before the start date.")
    if (date_to - date_from).days > 366:
        raise HTTPException(422, "Choose a range of up to one year.")
    zone = ZoneInfo(settings.dashboard_timezone)
    totals: dict[tuple[date, str], list[int]] = defaultdict(lambda: [0, 0])
    cancelled = 0
    for booking in await run_in_threadpool(_read_bookings, viewer):
        if booking.created_at is None or (product and booking.product != product) or (booking.currency or "PKR") != "PKR":
            continue
        day = booking.created_at.astimezone(zone).date()
        if not date_from <= day <= date_to:
            continue
        if booking.status in CLOSED:
            cancelled += 1
            continue
        cell = totals[(day, booking.product)]
        cell[0] += 1
        cell[1] += int(booking.total_minor or 0)
    rows = [SalesRow(day=day, product=kind, bookings=count, sold_minor=sold) for (day, kind), (count, sold) in sorted(totals.items(), reverse=True)]
    return SalesReport(date_from=date_from, date_to=date_to, bookings=sum(r.bookings for r in rows), sold_minor=sum(r.sold_minor for r in rows),
                       cancelled=cancelled, rows=rows)
