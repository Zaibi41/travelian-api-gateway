from typing import Annotated, Literal
from uuid import UUID

from fastapi import APIRouter, Depends, Query
from starlette.concurrency import run_in_threadpool

from app.core.agency_security import require_local_admin
from app.core.authentication import AuthenticatedUser
from app.db import admin_users as store
from app.schemas.admin_users import (
    AdminOverview,
    PasswordReset,
    UserInvite,
    RoleAccess,
    RoleAccessChange,
    RoleRecord,
    UserAdminEvent,
    UserRecord,
    UserRoleChange,
    UserStatusChange,
)

router = APIRouter(
    prefix="/admin",
    tags=["user administration"],
    dependencies=[Depends(require_local_admin)],
)
Admin = Annotated[AuthenticatedUser, Depends(require_local_admin)]
Limit = Annotated[int, Query(ge=1, le=100)]
Offset = Annotated[int, Query(ge=0, le=100000)]


@router.get("/users", response_model=list[UserRecord])
async def list_users(
    limit: Limit = 20,
    offset: Offset = 0,
    role_id: Annotated[int | None, Query(ge=1, le=6)] = None,
    active: bool | None = None,
    audience: Literal["staff", "agency", "all"] | None = None,
    q: Annotated[str | None, Query(max_length=100)] = None,
):
    """Users > Users. `audience`: staff (Super Admin, Admin, Staff), agency (Agency Owner, Agency Staff) or all.
    `q` matches name, email or agency name."""
    return await run_in_threadpool(store.list_users, limit, offset, role_id, active, audience, (q or "").strip() or None)


@router.get("/users/{user_id}", response_model=UserRecord)
async def get_user(user_id: UUID):
    return await run_in_threadpool(store.get_user, user_id)


@router.patch("/users/{user_id}/role", response_model=UserRecord)
async def change_role(user_id: UUID, body: UserRoleChange, user: Admin):
    return await run_in_threadpool(
        store.change_user, user, user_id, body, "role_changed"
    )


@router.patch("/users/{user_id}/status", response_model=UserRecord)
async def change_status(user_id: UUID, body: UserStatusChange, user: Admin):
    return await run_in_threadpool(
        store.change_user, user, user_id, body, "status_changed"
    )


@router.post("/users/invite", response_model=UserRecord, status_code=201)
async def invite_user(body: UserInvite, user: Admin):
    """Add user: a verified account with this email gets the role; anyone else gets a Cognito invite email with a
    temporary password and is listed straight away. Agency roles need agency_id. Audited."""
    return await run_in_threadpool(store.invite, user, str(body.email), body.name, body.role, body.agency_id, body.reason)


@router.post("/users/{user_id}/reset-password", response_model=UserRecord)
async def reset_password(user_id: UUID, body: PasswordReset, user: Admin):
    """Cognito emails the user a code to choose a new password at their next sign-in. No password is shown here."""
    return await run_in_threadpool(store.reset_password, user, user_id, body.reason.strip())


@router.post("/users/{user_id}/reset-authenticator", response_model=UserRecord)
async def reset_authenticator(user_id: UUID, body: PasswordReset, user: Admin):
    """Lost phone: turns the user's authenticator app off; they set it up again at their next sign-in. The reason says
    how the person was checked. Audited."""
    return await run_in_threadpool(store.reset_authenticator, user, user_id, body.reason.strip())


@router.get("/users/{user_id}/history", response_model=list[UserAdminEvent])
async def user_history(user_id: UUID, limit: Limit = 20, offset: Offset = 0):
    return await run_in_threadpool(store.history, user_id, limit, offset)


@router.get("/roles", response_model=list[RoleRecord])
async def list_roles():
    return await run_in_threadpool(store.roles)


@router.get("/roles/access", response_model=list[RoleAccess])
async def role_access():
    """Users > Roles: each role's access per admin menu module. Super Admin is locked to full access."""
    return await run_in_threadpool(store.role_access)


@router.put("/roles/{role}/access", response_model=RoleAccess)
async def change_role_access(role: str, body: RoleAccessChange, user: Admin):
    """Super Admin only. Sets every module's level ("none", "view" or "edit") for one role; written to the audit log."""
    return await run_in_threadpool(store.change_role_access, user, role, dict(body.modules), body.reason)


@router.get("/dashboard/overview", response_model=AdminOverview)
async def dashboard_overview():
    return await run_in_threadpool(store.overview)
