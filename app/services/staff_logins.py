"""A Travelian team member's sign-in, made by a Super Admin (travelian#426): create it, issue a new temporary password and
send the sign-in details again. Same rules as agency_logins: the temporary password is generated here, returned once in
the answer to the call that made it, put in the email only if asked, and kept nowhere (no database, audit entry or log).

Only a Super Admin does any of this, and only for the roles Admin and Staff. Everything is checked here, not on the page.
"""

from __future__ import annotations

import logging
from uuid import uuid4

from fastapi import HTTPException
from sqlalchemy import text

from app.core import cognito_admin
from app.core.config import settings
from app.db import admin_users, temporary_passwords
from app.db.agencies import transaction
from app.db.finance import Actor, audit
from app.db.users import ensure_user
from app.services import agency_welcome, email_templates

logger = logging.getLogger(__name__)

SENT, NOT_SENT = "staff_login_email_sent", "staff_login_email_not_sent"
ROLE_IDS = {"admin": admin_users.ROLE_IDS["admin"], "staff": admin_users.ROLE_IDS["staff"]}


def sign_in_url() -> str:
    return f"{(settings.admin_site_url or settings.public_site_url).rstrip('/')}/signin"


def _super_admin(connection, identity) -> Actor:
    local = ensure_user(connection, identity)
    if local.role != "super_admin":
        raise HTTPException(403, "Only a Super Admin can add Travelian staff or give them a sign-in.")
    return Actor(local.id, local.role)


def _target(connection, user_id: str) -> dict:
    row = connection.execute(text(
        "SELECT u.id, u.email, u.display_name, u.active, u.cognito_username, r.name AS role FROM users u JOIN roles r ON r.id = u.role_id"
        " WHERE u.id = :id"), {"id": user_id}).mappings().one_or_none()
    if row is None:
        raise HTTPException(404, "User not found.")
    if row["role"] not in ROLE_IDS:
        raise HTTPException(409, "Only an Admin or Staff user can be given a temporary password here.")
    if not row["active"]:
        raise HTTPException(409, "This user is disabled. Enable them first.")
    return dict(row)


def _send(identity, user_id: str, email: str, name: str | None, role: str, password: str | None, temporary: bool) -> str | None:
    """None when the email went out, else why not. Every try is written to the audit log; it never undoes the sign-in."""
    try:
        error = agency_welcome._deliver(email, email_templates.staff_welcome(
            name, admin_users.ROLE_LABELS[role], email, temporary=temporary, password=password))
    except Exception as problem:  # noqa: BLE001 - the sign-in exists; the Super Admin must still get the password
        logger.error("Staff sign-in email not handled", extra={"error_type": type(problem).__name__})
        error = "The email wasn't sent. Use Resend sign-in details."
    with transaction() as connection:
        local = ensure_user(connection, identity)
        audit(connection, Actor(local.id, local.role), NOT_SENT if error else SENT, "user", user_id,
              after={"to": email, **({"password_included": True} if password else {})}, reason=error)
    return error


def _answer(identity, user_id, email, name, role, password, expires_at, include_password, *, send: bool) -> dict:
    error = _send(identity, user_id, email, name, role, password if include_password else None, True) if send else None
    return {"user_id": user_id, "username": email, "temporary_password": password, "expires_at": expires_at,
            "sign_in_url": sign_in_url(), "email_sent": send and error is None, "email_error": error, "existing_account": False}


def create(identity, email: str, name: str, phone: str | None, role: str, include_password: bool, reason: str | None) -> dict:
    """A new Admin or Staff sign-in. Someone who already has an account only gets the role (admin_users.invite), with no
    temporary password."""
    email = email.strip().lower()
    with transaction() as connection:
        actor = _super_admin(connection, identity)
        existing = connection.execute(text("SELECT id FROM users WHERE lower(email) = :e"), {"e": email}).scalars().all()
    reason = reason or "Travelian team sign-in"
    if len(existing) > 1:
        raise HTTPException(409, "More than one account uses this email. Ask Travelian support to merge them first.")
    if existing:
        user = admin_users.invite(identity, email, name, role, None, reason)
        return {"user_id": user.user_id, "username": email, "temporary_password": None, "expires_at": None, "sign_in_url": sign_in_url(),
                "email_sent": False, "email_error": None, "existing_account": True}
    password = cognito_admin.temporary_password()
    username, sub = cognito_admin.invite_user(email, name, password)
    user_id = str(uuid4())
    with transaction() as connection:
        # profile_synced_at stays empty until their first sign-in: that is how "signed in yet" is known.
        connection.execute(
            text("INSERT INTO users (id, cognito_issuer, cognito_sub, role_id, email, display_name, cognito_username)"
                 " VALUES (:id, :issuer, :sub, :role, :email, :name, :username)"),
            {"id": user_id, "issuer": settings.cognito_issuer, "sub": sub, "role": ROLE_IDS[role], "email": email, "name": name,
             "username": username})
        audit(connection, actor, "user_invited", "user", user_id,
              after={"email": email, "name": name, "role": role, **({"phone": phone} if phone else {})}, reason=reason)
        audit(connection, actor, temporary_passwords.ISSUED, "user", user_id)
        state = temporary_passwords.state(connection, user_id)
    return _answer(identity, user_id, email, name, role, password, state.expires_at, include_password, send=True)


def reset(identity, user_id: str, include_password: bool) -> dict:
    with transaction() as connection:
        actor = _super_admin(connection, identity)
        target = _target(connection, user_id)
        if not target["cognito_username"]:
            raise HTTPException(409, "This person hasn't signed in yet, so their sign-in account isn't known.")
        password = cognito_admin.temporary_password()
        cognito_admin.set_temporary_password(target["cognito_username"], password)
        audit(connection, actor, temporary_passwords.ISSUED, "user", user_id)
        state = temporary_passwords.state(connection, user_id)
    return _answer(identity, user_id, target["email"], target["display_name"], target["role"], password, state.expires_at,
                   include_password, send=include_password)


def send_details(identity, user_id: str) -> dict:
    """The sign-in link and username again. No password: it is not kept (use Reset password for a new one)."""
    with transaction() as connection:
        _super_admin(connection, identity)
        target = _target(connection, user_id)
        temporary = temporary_passwords.state(connection, user_id).must_change
    if not target["email"]:
        return {"sent": False, "error": "There is no email address for this person."}
    error = _send(identity, user_id, target["email"], target["display_name"], target["role"], None, temporary)
    return {"sent": error is None, "error": error}
