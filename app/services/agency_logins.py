"""An agency's owner sign-in, made by Travelian staff (travelian#426): create it, issue a new temporary password, send
the sign-in details again, and say whether the owner has signed in.

The temporary password is generated here, returned once in the answer to the call that made it, put in the email only if
staff ask, and kept nowhere (no database, audit entry or log).
"""

from __future__ import annotations

from uuid import uuid4

from fastapi import HTTPException
from sqlalchemy import text

from app.core import cognito_admin
from app.core.config import settings
from app.db import temporary_passwords
from app.db.agencies import transaction
from app.db.finance import Actor, audit
from app.db.users import ensure_user
from app.services import agency_welcome

OWNER_ROLE_ID = 2

_OWNERS = (
    "SELECT u.id AS user_id, u.email, u.display_name, u.active, u.cognito_username,"
    " CASE WHEN u.profile_synced_at IS DISTINCT FROM u.created_at THEN u.profile_synced_at END AS seen_at,"
    " u.profile_synced_at IS NOT NULL AND u.profile_synced_at = u.created_at AS unknown"
    " FROM agency_cognito_assignments x JOIN users u ON u.id = x.user_id"
    " WHERE x.agency_id = :a AND u.role_id = :role ORDER BY x.created_at, u.id")


def _administrator(connection, identity) -> Actor:
    local = ensure_user(connection, identity)
    if local.role not in ("super_admin", "admin"):
        raise HTTPException(403, "Only a Super Admin or Admin can manage an agency's sign-in.")
    return Actor(local.id, local.role)


def _agency(connection, agency_id: str, lock: bool = False) -> dict:
    row = connection.execute(text(
        "SELECT a.name, a.status, a.contact_name, a.contact_email, p.status AS application_status"
        " FROM agencies a JOIN agency_applications p ON p.agency_id = a.id WHERE a.id = :id" + (" FOR UPDATE OF a" if lock else "")),
        {"id": agency_id}).mappings().one_or_none()
    if row is None:
        raise HTTPException(404, "Agency not found.")
    return dict(row)


def _active(agency: dict) -> None:
    if agency["application_status"] != "approved" or agency["status"] != "active":
        raise HTTPException(409, "Only an approved, active agency can be given a sign-in.")


def owners(agency_id: str) -> list[dict]:
    """The agency's owners: signed in or not (None when it can't be known), and any temporary password still open."""
    with transaction() as connection:
        _agency(connection, agency_id)
        found = []
        for row in connection.execute(text(_OWNERS), {"a": agency_id, "role": OWNER_ROLE_ID}).mappings().all():
            temporary = temporary_passwords.state(connection, row["user_id"])
            found.append({
                "user_id": row["user_id"], "email": row["email"], "display_name": row["display_name"], "active": row["active"],
                "signed_in": True if row["seen_at"] else None if row["unknown"] else False,
                "temporary_password": ("expired" if temporary.expired else "open") if temporary.must_change else None,
                "temporary_password_expires_at": temporary.expires_at,
            })
        return found


def _issued(connection, actor: Actor, user_id: str, agency_id: str) -> temporary_passwords.State:
    audit(connection, actor, temporary_passwords.ISSUED, "user", user_id, after={"agency_id": agency_id})
    return temporary_passwords.state(connection, user_id)


def _answer(agency_id, identity, user_id, email, password, expires_at, include_password, *, send: bool) -> dict:
    error = None
    if send:
        try:
            error = agency_welcome.send_login(agency_id, identity, user_id, password if include_password else None)
        except Exception as problem:  # noqa: BLE001 - the sign-in exists; staff must still get the password
            agency_welcome.logger.error("Agency sign-in email not handled", extra={"error_type": type(problem).__name__})
            error = "The email wasn't sent. Use Resend sign-in details."
    return {"user_id": user_id, "username": email, "temporary_password": password, "expires_at": expires_at,
            "sign_in_url": f"{settings.b2b_site_url.rstrip('/')}/signin", "email_sent": send and error is None, "email_error": error}


def create(identity, agency_id: str, include_password: bool) -> dict:
    """The Agency Owner sign-in for the agency's contact person, for an agency that has no owner yet."""
    with transaction() as connection:
        actor = _administrator(connection, identity)
        agency = _agency(connection, agency_id, lock=True)
        _active(agency)
        email = (agency["contact_email"] or "").strip().lower()
        name = (agency["contact_name"] or "").strip()
        if not email or not name:
            raise HTTPException(409, "Add the contact person and email on the agency's Profile first.")
        if connection.execute(text(_OWNERS), {"a": agency_id, "role": OWNER_ROLE_ID}).first():
            raise HTTPException(409, "This agency already has an owner sign-in. Use Reset password on its Users tab.")
        if connection.scalar(text("SELECT 1 FROM users WHERE lower(email) = :e"), {"e": email}):
            raise HTTPException(409, f"{email} already has a Travelian account. Add it from the Users tab, or change the contact email.")
        password = cognito_admin.temporary_password()
        username, sub = cognito_admin.invite_user(email, name, password)
        user_id = str(uuid4())
        # profile_synced_at stays empty until their first sign-in: that is how "signed in yet" is known.
        connection.execute(
            text("INSERT INTO users (id, cognito_issuer, cognito_sub, role_id, email, display_name, cognito_username)"
                 " VALUES (:id, :issuer, :sub, :role, :email, :name, :username)"),
            {"id": user_id, "issuer": settings.cognito_issuer, "sub": sub, "role": OWNER_ROLE_ID, "email": email, "name": name,
             "username": username})
        connection.execute(text("INSERT INTO agency_cognito_assignments (agency_id, issuer, subject, user_id) VALUES (:a, :i, :s, :u)"),
                           {"a": agency_id, "i": settings.cognito_issuer, "s": sub, "u": user_id})
        audit(connection, actor, "user_invited", "user", user_id,
              after={"email": email, "name": name, "role": "agency_owner", "agency_id": agency_id}, reason="Agency owner sign-in")
        state = _issued(connection, actor, user_id, agency_id)
    return _answer(agency_id, identity, user_id, email, password, state.expires_at, include_password, send=True)


def _owner(connection, agency_id: str, user_id: str) -> dict:
    for row in connection.execute(text(_OWNERS), {"a": agency_id, "role": OWNER_ROLE_ID}).mappings():
        if row["user_id"] == user_id:
            if not row["active"]:
                raise HTTPException(409, "This user is disabled. Enable them first.")
            return dict(row)
    raise HTTPException(404, "Agency owner not found.")


def reset(identity, agency_id: str, user_id: str, include_password: bool) -> dict:
    with transaction() as connection:
        actor = _administrator(connection, identity)
        _active(_agency(connection, agency_id, lock=True))
        owner = _owner(connection, agency_id, user_id)
        if not owner["cognito_username"]:
            raise HTTPException(409, "This person hasn't signed in yet, so their sign-in account isn't known.")
        password = cognito_admin.temporary_password()
        cognito_admin.set_temporary_password(owner["cognito_username"], password)
        state = _issued(connection, actor, user_id, agency_id)
    return _answer(agency_id, identity, user_id, owner["email"], password, state.expires_at, include_password, send=include_password)


def send_details(identity, agency_id: str, user_id: str) -> dict:
    """The sign-in link and username again. No password: it is not kept (use Reset password for a new one)."""
    with transaction() as connection:
        _administrator(connection, identity)
        _active(_agency(connection, agency_id))
        _owner(connection, agency_id, user_id)
    error = agency_welcome.send_login(agency_id, identity, user_id)
    return {"sent": error is None, "error": error}
