"""Agency dashboard: the same figures as the admin dashboard, for the caller's own agency only.

Scope is the agency the caller is assigned to (agency_cognito_assignments, from the verified token): bookings made by
any user of that agency, or stamped with its agency_id. Never returns supplier cost, margin, profit, or supplier/provider
names (field visibility: agency roles never see them, and this cannot be granted).
"""

from dataclasses import dataclass
from datetime import datetime
from typing import Annotated
from zoneinfo import ZoneInfo

from fastapi import APIRouter, Depends, HTTPException, Query
from fastapi.concurrency import run_in_threadpool

from app.core.authentication import AuthenticatedUser, require_authenticated_user
from app.core.config import settings
from app.db import bookings as booking_store
from app.db.bookings import BookingRow, BookingsUnavailable
from app.schemas.admin_dashboard import AttentionQueue, BookingReport, DashboardFilterOptions, DashboardSummary, Period, Product
from app.services import admin_dashboard as figures

AGENCY_ROLES = {"agency_owner", "agency_staff"}

router = APIRouter(
    prefix="/agency",
    tags=["agency dashboard"],
    responses={
        403: {"description": "Caller is not an agency user with an agency."},
        503: {"description": "Dashboard booking data is not available."},
    },
)


@dataclass(frozen=True)
class AgencyViewer:
    user_id: str
    role: str
    agency_id: str


def _agency_viewer(identity: AuthenticatedUser) -> AgencyViewer:
    from sqlalchemy import text

    from app.db.agencies import transaction
    from app.db.users import ensure_user

    with transaction() as connection:
        profile = ensure_user(connection, identity)
        if profile.role not in AGENCY_ROLES:
            raise HTTPException(403, "Agency dashboard access denied.")
        agency_id = connection.execute(
            text("SELECT a.id FROM agency_cognito_assignments x JOIN agencies a ON a.id = x.agency_id "
                 "WHERE x.user_id = :user_id AND a.status = 'active'"), {"user_id": profile.id},
        ).scalar_one_or_none()
    if agency_id is None:
        raise HTTPException(403, "Agency dashboard access denied.")
    return AgencyViewer(user_id=profile.id, role=profile.role, agency_id=str(agency_id))


async def require_agency_user(user: Annotated[AuthenticatedUser, Depends(require_authenticated_user)]) -> AgencyViewer:
    return await run_in_threadpool(_agency_viewer, user)


Viewer = Annotated[AgencyViewer, Depends(require_agency_user)]


def _now() -> datetime:
    return datetime.now(ZoneInfo(settings.dashboard_timezone))


def _read_bookings(viewer: AgencyViewer, include_test: bool = False) -> list[BookingRow]:
    try:
        rows = booking_store.list_agency_dashboard_bookings(viewer.agency_id)
        if not include_test:  # travelian#380: no total, card or report reads a test booking
            rows = [row for row in rows if not row.is_test]
    except BookingsUnavailable:
        raise HTTPException(503, "Dashboard booking data is not available.") from None
    return [row for row in rows if row.status != "hold_unrecorded"]


@router.get("/dashboard/summary", response_model=DashboardSummary, response_model_exclude_none=True)
async def agency_dashboard_summary(viewer: Viewer, period: Period = "all", product: Product | None = None):
    query = figures.DashboardQuery(period=period, product=product, provider=None)
    bookings = await run_in_threadpool(_read_bookings, viewer, True)
    return figures.build_counted_summary(
        bookings, query, _now(), window_hours=settings.dashboard_expiring_hold_hours, can_see_margin=False, profit_loader=None,
    )


@router.get("/dashboard/booking-report", response_model=BookingReport)
async def agency_booking_report(viewer: Viewer, period: Period = "all"):
    bookings = await run_in_threadpool(_read_bookings, viewer)
    return figures.build_booking_report(bookings, period, _now())


@router.get("/attention-queue", response_model=AttentionQueue, response_model_exclude_none=True)
async def agency_attention_queue(viewer: Viewer, limit: Annotated[int, Query(ge=1, le=50)] = 6, product: Product | None = None):
    query = figures.DashboardQuery(period="all", product=product, provider=None)
    bookings = await run_in_threadpool(_read_bookings, viewer)
    return figures.build_attention_queue(bookings, query, _now(), settings.dashboard_expiring_hold_hours, limit)


@router.get("/dashboard/filter-options", response_model=DashboardFilterOptions, response_model_exclude_none=True)
async def agency_filter_options(viewer: Viewer):
    options = figures.build_filter_options([])
    options.providers = None  # supplier names: never for agency roles
    return options
