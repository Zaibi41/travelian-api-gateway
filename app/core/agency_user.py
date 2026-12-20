"""An active agency owner or agency staff member acting for their own agency (holds, saved people).

`AgencyViewer` is a BackOfficeUser with no supplier or cost visibility and no staff actions, plus the agency it works for.
Back-office callers keep their own viewer; any other role is refused.
"""

from dataclasses import dataclass
from typing import Annotated

from fastapi import Depends, HTTPException
from starlette.concurrency import run_in_threadpool

from app.core.authentication import AuthenticatedUser, require_authenticated_user
from app.core.field_visibility import NONE, BackOfficeUser, _back_office_user

AGENCY_ROLES = ("agency_owner", "agency_staff")


@dataclass(frozen=True)
class AgencyViewer(BackOfficeUser):
    agency_id: str | None = None


@dataclass(frozen=True)
class PartnerViewer(AgencyViewer):
    """A partner's machine client. It sees and pays what its agency's owner would (same role, providers and
    visibility); it only differs in that it can't go on to price or book, so little or nothing is kept of its searches."""


def agency_id_of(viewer: BackOfficeUser) -> str | None:
    """The agency a viewer works for; None for back office (Travelian's own scope)."""
    return getattr(viewer, "agency_id", None)


def pricing_agency_of(viewer: BackOfficeUser) -> str | None:
    """The agency whose own pricing rules apply to this viewer (issue 379); None for Travelian's staff and the website."""
    return getattr(viewer, "agency_id", None) or getattr(viewer, "pricing_agency_id", None)


def resolve_agency_viewer(identity: AuthenticatedUser, actions: frozenset[str] = frozenset()) -> BackOfficeUser:
    from sqlalchemy import text

    from app.db.agencies import transaction
    from app.db.users import ensure_user

    with transaction() as connection:
        profile = ensure_user(connection, identity)
        agency_id = None
        if profile.role in AGENCY_ROLES:
            agency_id = connection.execute(
                text("SELECT a.id FROM agency_cognito_assignments x JOIN agencies a ON a.id = x.agency_id "
                     "WHERE x.user_id = :user_id AND a.status = 'active'"), {"user_id": profile.id},
            ).scalar_one_or_none()
        providers: frozenset[str] = frozenset()
        if agency_id is not None:
            from app.db import agency_access

            providers = agency_access.allowed(connection, str(agency_id))
    if profile.role in AGENCY_ROLES:
        if agency_id is None:
            raise HTTPException(403, "Your agency isn't active.")
        return AgencyViewer(user_id=profile.id, role=profile.role, visibility=NONE, actions=actions, agency_id=str(agency_id),
                            providers=providers)
    return _back_office_user(identity)


async def require_booking_user(user: Annotated[AuthenticatedUser, Depends(require_authenticated_user)]) -> BackOfficeUser:
    """Back office, or an active agency user (booking for their own agency)."""
    return await run_in_threadpool(resolve_agency_viewer, user)


BookingViewer = Annotated[BackOfficeUser, Depends(require_booking_user)]
