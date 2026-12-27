"""Cognito user-pool administration (Users > Reset password). Uses the server's AWS credentials.

Needs IAM permission `cognito-idp:AdminResetUserPassword` on the user pool in COGNITO_ISSUER. Without it the
gateway answers 503 "Password reset isn't set up on the server yet." and nothing changes. No password or token is
ever returned or logged: Cognito emails the user a code and they choose a new password at sign-in.
"""

import logging
import re
import secrets
from functools import lru_cache

import boto3
from botocore.config import Config
from botocore.exceptions import BotoCoreError, ClientError
from fastapi import HTTPException

from app.core.config import settings

logger = logging.getLogger(__name__)


class SignInWithoutAccount(HTTPException):
    """An invite for an email that has a sign-in in the user pool but no Travelian user (travelian#473): every caller
    checks the users table first. The answer carries `code` so it can be told apart from other 409s."""

    code = "sign_in_without_account"

    def __init__(self) -> None:
        super().__init__(409, "This email still has an old sign-in, with no Travelian user. Ask an administrator to remove it,"
                              " then try again. If the person signed up themselves, ask them to sign in once, then add them again.")


def pool() -> tuple[str, str]:
    match = re.fullmatch(r"https://cognito-idp\.([a-z0-9-]+)\.amazonaws\.com/([A-Za-z0-9_-]+)", settings.cognito_issuer or "")
    if not match:
        raise HTTPException(503, "Authentication is not configured.")
    return match.group(1), match.group(2)


@lru_cache(maxsize=4)
def admin_client(region: str):
    return boto3.client("cognito-idp", region_name=region,
                        config=Config(connect_timeout=3, read_timeout=8, retries={"total_max_attempts": 1, "mode": "standard"}))


def reset_password(username: str) -> None:
    region, pool_id = pool()
    try:
        admin_client(region).admin_reset_user_password(UserPoolId=pool_id, Username=username)
    except ClientError as exc:
        code = exc.response.get("Error", {}).get("Code")
        if code in ("AccessDeniedException", "UnrecognizedClientException", "InvalidClientTokenId"):
            logger.warning("Cognito password reset refused by AWS (%s): IAM permission missing", code)
            raise HTTPException(503, "Password reset isn't set up on the server yet.") from None
        if code == "UserNotFoundException":
            raise HTTPException(404, "This user isn't in the sign-in system any more.") from None
        if code in ("NotAuthorizedException", "InvalidParameterException"):
            raise HTTPException(409, "Cognito can't reset this user's password (for example, they sign in with Google or have no verified email).") from None
        if code == "LimitExceededException":
            raise HTTPException(429, "Too many password resets. Try again in a few minutes.") from None
        logger.warning("Cognito password reset failed: %s", code)
        raise HTTPException(502, "The sign-in system didn't answer. Try again.") from None
    except BotoCoreError:
        logger.warning("Cognito password reset failed: no answer or no AWS credentials")
        raise HTTPException(503, "Password reset isn't set up on the server yet.") from None


def reset_authenticator(username: str) -> None:
    """Turns the person's authenticator app off (lost phone); they set it up again. Needs IAM permission
    `cognito-idp:AdminSetUserMFAPreference` on the pool."""
    region, pool_id = pool()
    try:
        admin_client(region).admin_set_user_mfa_preference(
            UserPoolId=pool_id, Username=username, SoftwareTokenMfaSettings={"Enabled": False, "PreferredMfa": False})
    except ClientError as exc:
        code = exc.response.get("Error", {}).get("Code")
        if code in ("AccessDeniedException", "UnrecognizedClientException", "InvalidClientTokenId"):
            logger.warning("Cognito authenticator reset refused by AWS (%s): IAM permission missing", code)
            raise HTTPException(503, "Authenticator reset isn't set up on the server yet.") from None
        if code == "UserNotFoundException":
            raise HTTPException(404, "This user isn't in the sign-in system any more.") from None
        if code in ("NotAuthorizedException", "InvalidParameterException"):
            raise HTTPException(409, "Cognito can't reset this user's authenticator.") from None
        if code in ("LimitExceededException", "TooManyRequestsException"):
            raise HTTPException(429, "Too many resets. Try again in a few minutes.") from None
        logger.warning("Cognito authenticator reset failed: %s", code)
        raise HTTPException(502, "The sign-in system didn't answer. Try again.") from None
    except BotoCoreError:
        logger.warning("Cognito authenticator reset failed: no answer or no AWS credentials")
        raise HTTPException(503, "Authenticator reset isn't set up on the server yet.") from None


def delete_user(username: str) -> None:
    """Removes the sign-in account for good, so the email can sign up again. One that is already gone is fine.
    Needs IAM permission `cognito-idp:AdminDeleteUser` on the pool."""
    region, pool_id = pool()
    missing = "Deleting isn't set up on the server yet (AWS permission AdminDeleteUser). Nothing was deleted."
    try:
        admin_client(region).admin_delete_user(UserPoolId=pool_id, Username=username)
    except ClientError as exc:
        code = exc.response.get("Error", {}).get("Code")
        if code == "UserNotFoundException":
            return
        if code in ("AccessDeniedException", "UnrecognizedClientException", "InvalidClientTokenId"):
            logger.warning("Cognito delete refused by AWS (%s): IAM permission missing", code)
            raise HTTPException(503, missing) from None
        logger.warning("Cognito delete failed: %s", code)
        raise HTTPException(502, "The sign-in system didn't answer, so nothing was deleted. Try again.") from None
    except BotoCoreError:
        logger.warning("Cognito delete failed: no answer or no AWS credentials")
        raise HTTPException(503, missing) from None


def invite_user(email: str, name: str, temporary: str | None = None) -> tuple[str, str]:
    """Creates the person in the user pool; Cognito emails them a temporary password, and they choose their own at
    their first sign-in. The email is marked verified (Travelian staff typed it for them). Returns (username, sub).
    Needs IAM permission `cognito-idp:AdminCreateUser` on the pool.
    With `temporary` (travelian#426) that is the temporary password and Cognito sends nothing."""
    delivery = ({"TemporaryPassword": temporary, "MessageAction": "SUPPRESS"} if temporary else {"DesiredDeliveryMediums": ["EMAIL"]})
    region, pool_id = pool()
    try:
        answer = admin_client(region).admin_create_user(
            UserPoolId=pool_id, Username=email,
            UserAttributes=[{"Name": "email", "Value": email}, {"Name": "email_verified", "Value": "true"}, {"Name": "name", "Value": name}],
            **delivery,
        )
    except ClientError as exc:
        code = exc.response.get("Error", {}).get("Code")
        if code in ("AccessDeniedException", "UnrecognizedClientException", "InvalidClientTokenId"):
            logger.warning("Cognito invite refused by AWS (%s): IAM permission missing", code)
            raise HTTPException(503, "Inviting isn't set up on the server yet (AWS permission AdminCreateUser).") from None
        if code == "UsernameExistsException":
            raise SignInWithoutAccount() from None
        if code in ("InvalidParameterException", "InvalidPasswordException"):
            raise HTTPException(422, "Cognito didn't accept this email or name. Check them and try again.") from None
        if code == "LimitExceededException":
            raise HTTPException(429, "Too many invites. Try again in a few minutes.") from None
        logger.warning("Cognito invite failed: %s", code)
        raise HTTPException(502, "The sign-in system didn't answer. Try again.") from None
    except BotoCoreError:
        logger.warning("Cognito invite failed: no answer or no AWS credentials")
        raise HTTPException(503, "Inviting isn't set up on the server yet (AWS permission AdminCreateUser).") from None
    user = answer.get("User") or {}
    sub = next((a.get("Value") for a in user.get("Attributes", []) if a.get("Name") == "sub"), None)
    if not sub or not user.get("Username"):
        raise HTTPException(502, "The sign-in system didn't return the new account. Try again.")
    return user["Username"], sub


#: Marks a temporary password Travelian staff read out (travelian#426). The sign-in page offers "Update later" only for
#: these, not for the invites Cognito emails itself.
TEMPORARY_PREFIX = "Trv-"


def temporary_password() -> str:
    """A new random temporary password that meets the pool policy, without look-alike characters (it gets typed or
    pasted from WhatsApp). The caller shows it once; it is never stored or logged."""
    upper, lower, digits = "ABCDEFGHJKLMNPQRSTUVWXYZ", "abcdefghijkmnpqrstuvwxyz", "23456789"
    chars = [secrets.choice(upper), secrets.choice(lower), secrets.choice(digits)]
    chars += [secrets.choice(upper + lower + digits) for _ in range(9)]
    secrets.SystemRandom().shuffle(chars)
    return TEMPORARY_PREFIX + "".join(chars)


def set_temporary_password(username: str, password: str) -> None:
    """Replaces the person's password with a temporary one (they must choose their own; Cognito expires it after the
    pool's TemporaryPasswordValidityDays). Needs IAM permission `cognito-idp:AdminSetUserPassword` on the pool."""
    region, pool_id = pool()
    missing = "Resetting isn't set up on the server yet (AWS permission AdminSetUserPassword)."
    try:
        admin_client(region).admin_set_user_password(UserPoolId=pool_id, Username=username, Password=password, Permanent=False)
    except ClientError as exc:
        code = exc.response.get("Error", {}).get("Code")
        if code in ("AccessDeniedException", "UnrecognizedClientException", "InvalidClientTokenId"):
            logger.warning("Cognito temporary password refused by AWS (%s): IAM permission missing", code)
            raise HTTPException(503, missing) from None
        if code == "UserNotFoundException":
            raise HTTPException(404, "This user isn't in the sign-in system any more.") from None
        if code in ("NotAuthorizedException", "InvalidParameterException", "InvalidPasswordException"):
            raise HTTPException(409, "Cognito can't reset this user's password.") from None
        if code in ("LimitExceededException", "TooManyRequestsException"):
            raise HTTPException(429, "Too many password resets. Try again in a few minutes.") from None
        logger.warning("Cognito temporary password failed: %s", code)
        raise HTTPException(502, "The sign-in system didn't answer. Try again.") from None
    except BotoCoreError:
        logger.warning("Cognito temporary password failed: no answer or no AWS credentials")
        raise HTTPException(503, missing) from None
