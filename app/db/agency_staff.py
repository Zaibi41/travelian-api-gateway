"""An agency owner manages the agency's own staff: list, add (Agency Staff only), switch off or on, reset a password.

Every call is for the owner's own agency (passed in from the verified token, never from the request). The owner can't touch
themselves, another owner, or anyone outside the agency; no role is ever changed here. Each change is audited."""

from uuid import uuid4

from fastapi import HTTPException
from sqlalchemy import text

from app.core import cognito_admin
from app.core.config import settings
from app.db.agencies import transaction
from app.db.finance import Actor, audit

AGENCY_STAFF_ROLE_ID = 6


def staff(agency_id: str) -> list[dict]:
    with transaction() as connection:
        return [dict(row) for row in connection.execute(text(
            "SELECT u.id AS user_id, u.display_name, u.email, r.name AS role, u.active, x.created_at AS added_at"
            " FROM agency_cognito_assignments x JOIN users u ON u.id = x.user_id JOIN roles r ON r.id = u.role_id"
            " WHERE x.agency_id = :id ORDER BY r.name = 'agency_owner' DESC, lower(COALESCE(u.display_name, u.email, ''))"),
            {"id": agency_id}).mappings()]


def invite(agency_id: str, owner_id: str, email: str, name: str) -> list[dict]:
    """A new Agency Staff account: created in Cognito (an emailed temporary password) and added to this agency."""
    email = email.strip().lower()
    with transaction() as connection:
        if connection.scalar(text("SELECT 1 FROM users WHERE lower(email) = :e"), {"e": email}):
            raise HTTPException(409, "This email can't be added. Use a different email, or ask Travelian support.")
    username, sub = cognito_admin.invite_user(email, name)
    with transaction() as connection:
        user_id = str(uuid4())
        connection.execute(
            text("INSERT INTO users (id, cognito_issuer, cognito_sub, role_id, email, display_name, cognito_username, profile_synced_at)"
                 " VALUES (:id, :issuer, :sub, :role, :email, :name, :username, now())"),
            {"id": user_id, "issuer": settings.cognito_issuer, "sub": sub, "role": AGENCY_STAFF_ROLE_ID, "email": email, "name": name, "username": username})
        connection.execute(text("INSERT INTO agency_cognito_assignments (agency_id, issuer, subject, user_id) VALUES (:a, :i, :s, :u)"),
                           {"a": agency_id, "i": settings.cognito_issuer, "s": sub, "u": user_id})
        audit(connection, Actor(owner_id, "agency_owner"), "agency_staff_added", "user", user_id,
              after={"email": email, "name": name, "agency_id": agency_id}, reason="Added by the agency owner")
    return staff(agency_id)


def _member(connection, agency_id: str, owner_id: str, user_id: str):
    if user_id == owner_id:
        raise HTTPException(403, "You can't change your own account here.")
    row = connection.execute(
        text("SELECT u.id, u.active, u.revision, u.role_id, u.cognito_username, u.email FROM users u"
             " JOIN agency_cognito_assignments x ON x.user_id = u.id WHERE u.id = :u AND x.agency_id = :a FOR UPDATE OF u"),
        {"u": user_id, "a": agency_id}).mappings().one_or_none()
    if row is None:
        raise HTTPException(404, "Staff member not found.")
    if row["role_id"] != AGENCY_STAFF_ROLE_ID:
        raise HTTPException(403, "Only Agency Staff accounts can be changed here.")
    return row


def set_active(agency_id: str, owner_id: str, user_id: str, active: bool) -> list[dict]:
    with transaction() as connection:
        member = _member(connection, agency_id, owner_id, user_id)
        if member["active"] != active:
            connection.execute(text("UPDATE users SET active = :a, revision = revision + 1, updated_at = now() WHERE id = :u"), {"a": active, "u": user_id})
            audit(connection, Actor(owner_id, "agency_owner"), "agency_staff_enabled" if active else "agency_staff_disabled", "user", user_id,
                  before={"active": member["active"]}, after={"active": active}, reason="Changed by the agency owner")
    return staff(agency_id)


def reset_password(agency_id: str, owner_id: str, user_id: str) -> None:
    """Cognito emails the staff member a code; they choose a new password at their next sign-in."""
    with transaction() as connection:
        member = _member(connection, agency_id, owner_id, user_id)
        if not member["cognito_username"]:
            raise HTTPException(409, "This person hasn't signed in yet, so their sign-in account isn't known. Ask them to sign in once.")
    cognito_admin.reset_password(member["cognito_username"])
    with transaction() as connection:
        audit(connection, Actor(owner_id, "agency_owner"), "agency_staff_password_reset", "user", user_id,
              after={"email": member["email"]}, reason="Reset by the agency owner")
