from typing import Annotated, Literal

from fastapi import APIRouter, Depends, Response
from pydantic import BaseModel, ConfigDict, Field
from starlette.concurrency import run_in_threadpool

from app.core.authentication import AuthenticatedUser, require_authenticated_user, verify_id_token
from app.db.users import local_identity, save_profile

router = APIRouter(tags=["identity"])

Role = Literal["customer", "agency_owner", "super_admin", "staff", "admin", "agency_staff"]
ModuleLevel = Literal["view", "edit"]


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
    #: Admin menu module -> "view" or "edit" for this role (Users > Roles). Missing = no access. Super Admin: all "edit".
    modules: dict[str, ModuleLevel] = Field(default_factory=dict)


class ProfileSync(BaseModel):
    model_config = ConfigDict(extra="forbid")
    id_token: str = Field(min_length=20, max_length=16384)


@router.get("/auth/me", response_model=CurrentUser)
async def current_identity(
    user: Annotated[AuthenticatedUser, Depends(require_authenticated_user)],
    response: Response,
):
    response.headers["Cache-Control"] = "no-store"
    return await run_in_threadpool(local_identity, user)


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
