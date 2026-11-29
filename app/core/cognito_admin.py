"""Cognito user-pool administration (Users > Reset password). Uses the server's AWS credentials.

Needs IAM permission `cognito-idp:AdminResetUserPassword` on the user pool in COGNITO_ISSUER. Without it the
gateway answers 503 "Password reset isn't set up on the server yet." and nothing changes. No password or token is
ever returned or logged: Cognito emails the user a code and they choose a new password at sign-in.
"""

import logging
import re
from functools import lru_cache

import boto3
from botocore.config import Config
from botocore.exceptions import BotoCoreError, ClientError
from fastapi import HTTPException

from app.core.config import settings

logger = logging.getLogger(__name__)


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
