from typing import Annotated, Literal

from fastapi import APIRouter, Depends, Request, Response
from pydantic import BaseModel, ConfigDict, Field
from starlette.concurrency import run_in_threadpool

from app.core import mfa
from app.core.authentication import AuthenticatedUser, require_authenticated_user, verify_id_token
from app.core.config import settings
from app.db.users import local_identity, save_profile

router = APIRouter(tags=["identity"])

Role = Literal["customer", "agency_owner", "super_admin", "staff", "admin", "agency_staff"]
ModuleLevel = Literal["view", "edit"]


class MfaState(BaseModel):
    #: The account has an authenticator app turned on. None: it couldn't be checked with this sign-in.
    enrolled: bool | None
    #: Travelian staff must have one; agency users may.
    required: bool
    #: Refused until it is set up (MFA_STAFF_ENFORCE). False: reminded only.
    enforced: bool


class CurrentUser(BaseModel):
    subject: str
    issuer: str
    client_id: str
    user_id: str
    role_id: int
    role: Role
    agency_id: str | None = None
    agency_status: Literal["active", "suspended"] | None = None
    application_status: str | None = None
    #: travelian#568: the signed-in agency user's own agency, shown in the header. Left out for everyone else.
    agency_name: str | None = Field(default=None, exclude_if=lambda value: value is None)
    #: Admin menu module -> "view" or "edit" for this role (Users > Roles). Missing = no access. Super Admin: all "edit".
    modules: dict[str, ModuleLevel] = Field(default_factory=dict)


    #: travelian#383. Left out when authenticator sign-in is switched off, or for a customer.
    mfa: MfaState | None = Field(default=None, exclude_if=lambda value: value is None)
    #: Sign out of the portal after this many idle minutes. Left out: no idle sign-out.
    idle_timeout_minutes: int | None = Field(default=None, exclude_if=lambda value: value is None)


class ProfileSync(BaseModel):
    model_config = ConfigDict(extra="forbid")
    id_token: str = Field(min_length=20, max_length=16384)


@router.get("/auth/me", response_model=CurrentUser)
async def current_identity(
    user: Annotated[AuthenticatedUser, Depends(require_authenticated_user)],
    request: Request,
    response: Response,
):
    response.headers["Cache-Control"] = "no-store"
    identity = await run_in_threadpool(local_identity, user)
    if settings.session_idle_minutes:
        identity["idle_timeout_minutes"] = settings.session_idle_minutes
    if settings.mfa_enabled:
        token = request.headers.get("authorization", "").partition(" ")[2].strip()
        identity["mfa"] = await run_in_threadpool(mfa.state, user, identity["role"], identity["user_id"], token)
    return identity


@router.post("/auth/me/profile", status_code=204)
async def sync_profile(
    user: Annotated[AuthenticatedUser, Depends(require_authenticated_user)],
    body: ProfileSync,
):
    """Saves the signed-in user's name, email and Cognito username from their own Cognito ID token (verified: same
    pool, this app, same user). Called by the frontend after sign-in so Users can list people by name."""
    profile = await run_in_threadpool(verify_id_token, user, body.id_token)
    await run_in_threadpool(save_profile, user, profile.email, profile.name, profile.username)
    return Response(status_code=204)
