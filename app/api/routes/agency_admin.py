"""Agencies menu: add agencies and sub-agencies, their city, and their people. Super Admin and Admin (and the
Agencies module, app.core.modules). Website sign-ups keep their approve / reject routes in agencies.py."""

from datetime import datetime
from typing import Annotated, Literal
from uuid import UUID

from fastapi import APIRouter, Depends, Path, Query, Response
from pydantic import BaseModel, ConfigDict, Field, field_validator
from starlette.concurrency import run_in_threadpool

from app.core.agency_security import require_agency_read, require_agency_write
from app.core.authentication import AuthenticatedUser
from app.db import account_deletion, agency_access
from app.db import agency_admin as store
from app.services import agency_logins, agency_welcome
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


class AgencyDelete(BaseModel):
    model_config = ConfigDict(extra="forbid")
    reason: str = Field(min_length=1, max_length=1000)


@router.post("/{agency_id}/delete", status_code=204, responses={403: {}, 404: {}, 409: {}, 502: {}, 503: {}})
async def delete_agency(agency_id: AgencyId, body: AgencyDelete, viewer: Writer):
    """Super Admin only: deletes the agency, its users and their sign-in accounts for good. Refused when it has
    bookings, money or other records."""
    await run_in_threadpool(account_deletion.delete_agency, viewer, agency_id, body.reason.strip())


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


class AgencyOwnerLogin(BaseModel):
    """travelian#426: one Agency Owner's sign-in."""
    user_id: str
    email: str | None
    display_name: str | None
    active: bool
    #: Null when it can't be known (an account added before this was recorded).
    signed_in: bool | None
    temporary_password: Literal["open", "expired"] | None = Field(description="A staff-issued temporary password not replaced yet.")
    temporary_password_expires_at: datetime | None


class OwnerLoginRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    include_password_in_email: bool = False


class IssuedLogin(BaseModel):
    user_id: str
    username: str
    temporary_password: str = Field(description="Shown once: it is not stored and can't be read again.")
    expires_at: datetime
    sign_in_url: str
    email_sent: bool
    email_error: str | None


class SignInDetailsSent(BaseModel):
    sent: bool
    error: str | None


@router.get("/{agency_id}/owner-logins", response_model=list[AgencyOwnerLogin])
async def agency_owner_logins(agency_id: AgencyId, viewer: Reader):
    return await run_in_threadpool(agency_logins.owners, agency_id)


@router.post("/{agency_id}/owner-logins", response_model=IssuedLogin, status_code=201,
             responses={403: {}, 404: {}, 409: {"description": "Already has an owner, or the email has an account."}, 503: {}})
async def create_agency_owner_login(agency_id: AgencyId, body: OwnerLoginRequest, response: Response, viewer: Writer):
    """Super Admin and Admin: create the Agency Owner sign-in from the agency's contact person and email, send the welcome
    email, and return the temporary password this once."""
    response.headers["Cache-Control"] = "no-store"
    return await run_in_threadpool(agency_logins.create, viewer, agency_id, body.include_password_in_email)


@router.post("/{agency_id}/owner-logins/{user_id}/reset-password", response_model=IssuedLogin,
             responses={403: {}, 404: {}, 409: {}, 503: {}})
async def reset_agency_owner_password(agency_id: AgencyId, user_id: UUID, body: OwnerLoginRequest, response: Response, viewer: Writer):
    """A new temporary password, returned this once. Emailed only when include_password_in_email is set."""
    response.headers["Cache-Control"] = "no-store"
    return await run_in_threadpool(agency_logins.reset, viewer, agency_id, str(user_id), body.include_password_in_email)


@router.post("/{agency_id}/owner-logins/{user_id}/send-details", response_model=SignInDetailsSent, responses={403: {}, 404: {}, 409: {}})
async def send_agency_sign_in_details(agency_id: AgencyId, user_id: UUID, viewer: Writer):
    return await run_in_threadpool(agency_logins.send_details, viewer, agency_id, str(user_id))


@router.get("/{agency_id}/welcome-email", response_model=AgencyWelcomeEmail)
async def agency_welcome_email(agency_id: AgencyId, viewer: Reader):
    return await run_in_threadpool(agency_welcome.status, agency_id)


@router.post("/{agency_id}/welcome-email", response_model=AgencyWelcomeEmail,
             responses={404: {}, 409: {"description": "Not an approved, active agency with a sign-in."}})
async def resend_agency_welcome_email(agency_id: AgencyId, viewer: Writer):
    """Send the welcome email once more to the Agency Owner. Every try is audited."""
    return await run_in_threadpool(agency_welcome.resend, agency_id, viewer)
