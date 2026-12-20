"""Authenticator-app sign-in (travelian#383).

Cognito owns the second factor: a user who has turned it on is asked for the code by Cognito at every sign-in. The
gateway only asks Cognito whether the account has it (GetUser with the caller's own access token: no AWS credentials
or IAM permission), to show the portal what to ask for and, when MFA_STAFF_ENFORCE is on, to refuse Travelian staff
who haven't set it up. No secret, code or token is stored or logged.
"""

import logging
import time
from threading import Lock

import jwt
from botocore.exceptions import BotoCoreError, ClientError
from fastapi import HTTPException

from app.core import cognito_sessions
from app.core.config import settings

logger = logging.getLogger(__name__)

#: Travelian staff: the roles that must use an authenticator. Agency roles may; customers are never asked.
STAFF_ROLES = ("super_admin", "admin", "staff")
AGENCY_ROLES = ("agency_owner", "agency_staff")
#: GetUser needs this scope. Tokens from the email-and-password sign-in have it; hosted sign-in page tokens don't.
_SCOPE = "aws.cognito.signin.user.admin"
# Only "yes" is remembered, so a person who has just finished setup is let in at once.
_TTL_SECONDS = 300
_enrolled: dict[str, float] = {}
_lock = Lock()

SETUP_REQUIRED = "Set up your authenticator app to continue."


def forget(subject: str | None = None) -> None:
    with _lock:
        if subject is None:
            _enrolled.clear()
        else:
            _enrolled.pop(subject, None)


def _scopes(token: str) -> list[str]:
    # The signature was already verified by require_authenticated_user.
    try:
        return str(jwt.decode(token, options={"verify_signature": False}).get("scope", "")).split()
    except jwt.PyJWTError:
        return []


def enrolled(subject: str, token: str) -> bool | None:
    """True or False: the account has an authenticator turned on. None: Cognito can't be asked with this token, or
    didn't answer."""
    with _lock:
        if _enrolled.get(subject, 0) > time.monotonic():
            return True
    if _SCOPE not in _scopes(token):
        return None
    try:
        region, _ = cognito_sessions.configuration()
        answer = cognito_sessions.public_client(region).get_user(AccessToken=token)
    except (ClientError, BotoCoreError, HTTPException) as error:
        logger.warning("Authenticator status could not be read (%s)", type(error).__name__)
        return None
    result = "SOFTWARE_TOKEN_MFA" in (answer.get("UserMFASettingList") or [])
    if result:
        with _lock:
            _enrolled[subject] = time.monotonic() + _TTL_SECONDS
    return result


def state(user, role: str, user_id: str, token: str) -> dict | None:
    """What GET /v1/auth/me tells the portal. None: switched off, or a customer."""
    if not settings.mfa_enabled or role not in STAFF_ROLES + AGENCY_ROLES:
        return None
    required = role in STAFF_ROLES
    result = enrolled(user.subject, token)
    enforced = required and settings.mfa_staff_enforce
    if required and result is False and not enforced:
        logger.warning("Staff without an authenticator app (report only): user %s", user_id)
    return {"enrolled": result, "required": required, "enforced": enforced}


def _staff(user) -> bool:
    from sqlalchemy import text

    from app.db.users import transaction

    with transaction() as connection:
        role = connection.scalar(
            text("SELECT r.name FROM users u JOIN roles r ON r.id=u.role_id WHERE u.cognito_issuer=:i AND u.cognito_sub=:s"),
            {"i": user.issuer, "s": user.subject},
        )
    return role in STAFF_ROLES


def require_for_staff(user, token: str, path: str) -> None:
    """Enforce mode only. The identity routes stay open so the portal can learn the role and show the setup screen."""
    if path in (f"{settings.api_prefix}/auth/me", f"{settings.api_prefix}/auth/me/profile") or not _staff(user):
        return
    result = enrolled(user.subject, token)
    if result is True:
        return
    if result is None:
        raise HTTPException(403, "Your authenticator couldn't be checked. Sign out, then sign in with your email and password.")
    raise HTTPException(403, SETUP_REQUIRED)
