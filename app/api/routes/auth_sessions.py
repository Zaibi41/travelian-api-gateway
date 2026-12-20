from datetime import datetime
from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException, Request, Response
from fastapi.exceptions import RequestValidationError
from fastapi.routing import APIRoute
from pydantic import BaseModel, ConfigDict, Field, SecretStr
from starlette.concurrency import run_in_threadpool

from app.core import cognito_sessions
from app.core.authentication import AuthenticatedUser, require_authenticated_user
from app.db import password_changes
from app.schemas.auth_sessions import (
    ForgotPasswordRequest,
    LoginRequest,
    PasswordResetMessage,
    RefreshRequest,
    ResetPasswordRequest,
    TokenResponse,
)

NO_STORE = {"Cache-Control": "no-store", "Pragma": "no-cache"}


class PrivateAuthRoute(APIRoute):
    def get_route_handler(self):
        handler = super().get_route_handler()

        async def private_handler(request):
            try:
                response = await handler(request)
            except RequestValidationError:
                # Standard validation errors may echo passwords or refresh tokens.
                raise HTTPException(
                    422, "Invalid authentication request.", headers=NO_STORE
                ) from None
            except HTTPException as exc:
                exc.headers = {**(exc.headers or {}), **NO_STORE}
                raise
            response.headers.update(NO_STORE)
            return response

        return private_handler


SignedIn = Annotated[AuthenticatedUser, Depends(require_authenticated_user)]
router = APIRouter(prefix="/auth", tags=["identity"], route_class=PrivateAuthRoute)


@router.post("/login", response_model=TokenResponse)
async def login(body: LoginRequest):
    return await run_in_threadpool(
        cognito_sessions.login, body.username, body.password.get_secret_value()
    )


@router.post("/refresh", response_model=TokenResponse, response_model_exclude_none=True)
async def refresh(body: RefreshRequest):
    return await run_in_threadpool(
        cognito_sessions.refresh, body.refresh_token.get_secret_value()
    )


@router.post("/logout", status_code=204)
async def logout(body: RefreshRequest):
    await run_in_threadpool(
        cognito_sessions.logout, body.refresh_token.get_secret_value()
    )
    return Response(status_code=204)


@router.post("/forgot-password", response_model=PasswordResetMessage)
async def forgot_password(body: ForgotPasswordRequest):
    return await run_in_threadpool(cognito_sessions.forgot_password, body.username)


@router.post("/reset-password", response_model=PasswordResetMessage)
async def reset_password(body: ResetPasswordRequest):
    result = await run_in_threadpool(
        cognito_sessions.reset_password,
        body.username,
        body.confirmation_code.get_secret_value(),
        body.new_password.get_secret_value(),
    )
    await run_in_threadpool(password_changes.reset_by_code, body.username)
    return result


class TemporaryPasswordStatus(BaseModel):
    """travelian#426: whether a temporary password issued by staff is still to be replaced."""
    must_change: bool
    expired: bool
    expires_at: datetime | None


class PasswordUpdate(BaseModel):
    model_config = ConfigDict(extra="forbid")
    current_password: SecretStr = Field(min_length=1, max_length=256, repr=False)
    new_password: SecretStr = Field(min_length=1, max_length=256, repr=False)


@router.get("/me/password", response_model=TemporaryPasswordStatus)
async def temporary_password_status(user: SignedIn):
    return await run_in_threadpool(password_changes.status, user)


@router.post("/me/password", status_code=204,
             responses={403: {"description": "The temporary password has expired."}, 409: {"description": "Nothing to update."}})
async def update_temporary_password(body: PasswordUpdate, request: Request, user: SignedIn):
    """Replace the temporary password. The access token in Authorization is the one Cognito changes the password for."""
    current, new = body.current_password.get_secret_value(), body.new_password.get_secret_value()
    if current == new:
        raise HTTPException(422, "Choose a password different from the temporary one.")
    await run_in_threadpool(password_changes.check, user)
    token = request.headers["authorization"].split(" ", 1)[1]
    await run_in_threadpool(cognito_sessions.change_password, token, current, new)
    await run_in_threadpool(password_changes.updated, user)
    return Response(status_code=204)
