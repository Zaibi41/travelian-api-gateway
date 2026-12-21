"""The person replacing a temporary password (travelian#426). The gateway makes the change in Cognito itself, so it knows
it happened; a page saying "I changed it" would prove nothing."""

import logging

from fastapi import HTTPException
from sqlalchemy import text

from app.db import temporary_passwords
from app.db.agencies import transaction
from app.db.finance import Actor, audit

logger = logging.getLogger(__name__)


def _state(connection, identity):
    """Without ensure_user: an expired temporary password must be reported here, not refused."""
    row = connection.execute(text(
        "SELECT u.id, r.name AS role, u.active FROM users u JOIN roles r ON r.id = u.role_id"
        " WHERE u.cognito_issuer = :issuer AND u.cognito_sub = :subject"),
        {"issuer": identity.issuer, "subject": identity.subject}).one_or_none()
    if row is None:
        return None, temporary_passwords.State()
    if not row.active:
        raise HTTPException(403, "User account is inactive.")
    return row, temporary_passwords.state(connection, row.id)


def status(identity) -> dict:
    with transaction() as connection:
        _, state = _state(connection, identity)
    return {"must_change": state.must_change, "expired": state.expired, "expires_at": state.expires_at}


def check(identity) -> None:
    with transaction() as connection:
        _, state = _state(connection, identity)
    if state.expired:
        raise HTTPException(403, temporary_passwords.EXPIRED_MESSAGE)
    if not state.must_change:
        raise HTTPException(409, "There is no temporary password to update.")


def updated(identity) -> None:
    with transaction() as connection:
        user, state = _state(connection, identity)
        if state.must_change:
            audit(connection, Actor(user.id, user.role), temporary_passwords.UPDATED, "user", user.id)


def reset_by_code(username: str) -> None:
    """Forgot password with the emailed code also replaces a temporary password. Never fails the reset itself."""
    try:
        with transaction() as connection:
            for row in connection.execute(text(
                    "SELECT u.id, r.name AS role FROM users u JOIN roles r ON r.id = u.role_id"
                    " WHERE lower(u.email) = lower(:u) OR u.cognito_username = :u"), {"u": username.strip()}).all():
                if temporary_passwords.state(connection, row.id).must_change:
                    audit(connection, Actor(row.id, row.role), temporary_passwords.UPDATED, "user", row.id)
    except Exception as error:  # noqa: BLE001
        logger.error("Temporary password state not updated", extra={"error_type": type(error).__name__})
