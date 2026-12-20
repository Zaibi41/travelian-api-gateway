"""Agencies menu: add agencies and sub-agencies, their city, and their people. Super Admin and Admin (and the
Agencies module, app.core.modules). Website sign-ups keep their approve / reject routes in agencies.py."""

from datetime import datetime
from typing import Annotated, Literal

from fastapi import APIRouter, Depends, Path, Query
from pydantic import BaseModel, ConfigDict, Field, field_validator
from starlette.concurrency import run_in_threadpool

from app.core.agency_security import require_agency_read, require_agency_write
from app.core.authentication import AuthenticatedUser
from app.db import agency_access
from app.db import agency_admin as store
from app.services import agency_welcome
from app.schemas.agency_applications import AgencyApplicationRequest, ContactEmail, ContactName, ContactPhone

router = APIRouter(prefix="/admin/agencies", tags=["agencies"])
Reader = Annotated[AuthenticatedUser, Depends(require_agency_read)]
Writer = Annotated[AuthenticatedUser, Depends(require_agency_write)]
AgencyId = Annotated[str, Path(pattern=r"^[A-Za-z0-9][A-Za-z0-9_-]{0,127}$")]


def _text(value: str | None, limit: int) -> str | None:
    if value is None:
        return None
    value = " ".join(value.split())
    return AgencyApplicationRequest.valid_name(value)[:limit] if value else None


class AgencyCreate(BaseModel):
    model_config = ConfigDict(extra="forbid")
    agency_name: str = Field(min_length=1, max_length=200)
    city: str | None = Field(None, max_length=100)
    contact_name: ContactName
    contact_email: ContactEmail
    contact_phone: ContactPhone
    parent_agency_id: str | None = Field(None, pattern=r"^[A-Za-z0-9][A-Za-z0-9_-]{0,127}$")

    @field_validator("agency_name")
    @classmethod
    def name(cls, value):
        return _text(value, 200)

    @field_validator("city")
    @classmethod
    def city_name(cls, value):
        return _text(value, 100)


class CityChange(BaseModel):
    model_config = ConfigDict(extra="forbid")
    city: str | None = Field(None, max_length=100)
    expected_revision: int = Field(ge=1)

    @field_validator("city")
    @classmethod
    def city_name(cls, value):
        return _text(value, 100)


class AgencyProfileChange(BaseModel):
    """Super Admin edit of the Profile tab. Send every field; fields left as they are aren't audited."""
    model_config = ConfigDict(extra="forbid")
    agency_name: str = Field(min_length=1, max_length=200)
    contact_name: ContactName
    contact_email: ContactEmail
    contact_phone: ContactPhone
    city: str | None = Field(None, max_length=100)
    expected_revision: int = Field(ge=1)

    @field_validator("agency_name")
    @classmethod
    def name(cls, value):
        return _text(value, 200)

    @field_validator("city")
    @classmethod
    def city_name(cls, value):
        return _text(value, 100)


class AgencyView(BaseModel):
    agency_id: str
    agency_name: str
    city: str | None
    parent_agency_id: str | None
    parent_agency_name: str | None
    agency_status: Literal["active", "suspended"]
    application_status: Literal["pending_review", "more_information_required", "approved", "rejected"]
    submitted_at: datetime
    revision: int
    contact_name: str | None
    contact_email: str | None
    contact_phone: str | None
    user_count: int
    sub_agency_count: int
    #: Sum of the agency's wallet entries in paisa; null when wallets aren't set up.
    wallet_balance_minor: int | None


class AgencyUser(BaseModel):
    user_id: str
    display_name: str | None
    email: str | None
    role: str
    active: bool
    added_at: datetime


class AgencyUserAdd(BaseModel):
    model_config = ConfigDict(extra="forbid")
    email: ContactEmail
    role: Literal["agency_owner", "agency_staff"]
    reason: str = Field(min_length=1, max_length=1000)


class AgencyProvider(BaseModel):
    code: str
    name: str
    product: Literal["flights", "groups", "hotels"]
    status: Literal["testing", "live"] = Field(description="Only a live provider can be turned on.")
    allowed: bool = Field(description="On for this agency: it may search and book this provider.")


class AgencyAccess(BaseModel):
    providers: list[AgencyProvider]


class AgencyProviderChange(BaseModel):
    model_config = ConfigDict(extra="forbid")
    allowed: bool


@router.get("/list", response_model=list[AgencyView])
async def list_agencies(viewer: Reader, view: Literal["agencies", "requests"] = "agencies",
                        q: Annotated[str | None, Query(max_length=100)] = None,
                        parent_agency_id: Annotated[str | None, Query(pattern=r"^[A-Za-z0-9][A-Za-z0-9_-]{0,127}$")] = None,
                        limit: Annotated[int, Query(ge=1, le=200)] = 100, offset: Annotated[int, Query(ge=0)] = 0):
    """Agencies list (approved, top level), one agency's sub-agencies (parent_agency_id), or Pending requests."""
    return await run_in_threadpool(store.listing, view, (q or "").strip() or None, parent_agency_id, limit, offset)


@router.post("", response_model=AgencyView, status_code=201)
async def create_agency(body: AgencyCreate, viewer: Writer):
    """Add an agency (or a sub-agency with parent_agency_id). It is active straight away; its people are added after."""
    return await run_in_threadpool(store.create, viewer, body)


@router.get("/{agency_id}/profile", response_model=AgencyView)
async def agency_profile(agency_id: AgencyId, viewer: Reader):
    return await run_in_threadpool(store.get, agency_id)


@router.put("/{agency_id}/city", response_model=AgencyView)
async def set_city(agency_id: AgencyId, body: CityChange, viewer: Writer):
    return await run_in_threadpool(store.set_city, viewer, agency_id, body.city, body.expected_revision)


@router.patch("/{agency_id}/profile", response_model=AgencyView)
async def change_profile(agency_id: AgencyId, body: AgencyProfileChange, viewer: Writer):
    """Super Admin only (checked in the store): name, contact person, email, phone and city. Wallet, bookings, users and
    sub-agencies are untouched. Each changed field is audited with its old and new value."""
    return await run_in_threadpool(store.change_profile, viewer, agency_id, body)


@router.get("/{agency_id}/users", response_model=list[AgencyUser])
async def agency_users(agency_id: AgencyId, viewer: Reader):
    return await run_in_threadpool(store.users, agency_id)


@router.post("/{agency_id}/users", response_model=list[AgencyUser])
async def add_agency_user(agency_id: AgencyId, body: AgencyUserAdd, viewer: Writer):
    """Give an existing Travelian account (signed in once) an agency role in this agency."""
    return await run_in_threadpool(store.add_user, viewer, agency_id, str(body.email), body.role, body.reason.strip())


@router.get("/{agency_id}/access", response_model=AgencyAccess)
async def agency_provider_access(agency_id: AgencyId, viewer: Reader):
    """Which providers this agency (or sub-agency: its own list) may search and book, per product."""
    return await run_in_threadpool(agency_access.get, agency_id)


@router.put("/{agency_id}/access/{code}", response_model=AgencyAccess,
            responses={404: {}, 409: {"description": "The agency isn't approved."}, 422: {"description": "A Testing provider."}})
async def change_agency_provider_access(agency_id: AgencyId, code: Annotated[str, Path(max_length=40)], body: AgencyProviderChange,
                                        viewer: Writer):
    """Turn one provider on or off for this agency. It applies to the agency's next request, and is audited."""
    return await run_in_threadpool(agency_access.change, viewer, agency_id, code, body.allowed)


class AgencyWelcomeEmail(BaseModel):
    """travelian#413: the welcome email's last delivery, from the audit log."""
    sent_at: datetime | None
    sent_to: str | None
    #: Why the latest try did not go out; null when it did or none was made.
    last_error: str | None


@router.get("/{agency_id}/welcome-email", response_model=AgencyWelcomeEmail)
async def agency_welcome_email(agency_id: AgencyId, viewer: Reader):
    return await run_in_threadpool(agency_welcome.status, agency_id)


@router.post("/{agency_id}/welcome-email", response_model=AgencyWelcomeEmail,
             responses={404: {}, 409: {"description": "Not an approved, active agency with a sign-in."}})
async def resend_agency_welcome_email(agency_id: AgencyId, viewer: Writer):
    """Send the welcome email once more to the Agency Owner. Every try is audited."""
    return await run_in_threadpool(agency_welcome.resend, agency_id, viewer)
