"""PostgreSQL is the role authority. Cognito groups never elevate local users."""

from uuid import uuid4

from fastapi import HTTPException
from pydantic import BaseModel
from sqlalchemy import text

from app.db import temporary_passwords
from app.db.agencies import transaction


class UserProfile(BaseModel):
    id: str
    role_id: int
    role: str
    active: bool


def ensure_user(connection, identity):
    added = connection.execute(
        text(
            "INSERT INTO users (id,cognito_issuer,cognito_sub) VALUES (:id,:issuer,:subject) ON CONFLICT (cognito_issuer,cognito_sub) DO NOTHING"
        ),
        {"id": str(uuid4()), "issuer": identity.issuer, "subject": identity.subject},
    )
    # A token issued before the account was deleted stays valid for a while; it must not bring the user back.
    # Raising rolls the insert back. Only checked when a row was just added.
    if added.rowcount and connection.scalar(
            text("SELECT 1 FROM finance_audit_log WHERE action='user_deleted' AND before->>'sub'=:subject LIMIT 1"),
            {"subject": identity.subject}):
        raise HTTPException(403, "This account was deleted.")
    row = (
        connection.execute(
            text(
                "SELECT u.id,u.role_id,r.name AS role,u.active FROM users u JOIN roles r ON r.id=u.role_id WHERE cognito_issuer=:issuer AND cognito_sub=:subject"
            ),
            {"issuer": identity.issuer, "subject": identity.subject},
        )
        .mappings()
        .one()
    )
    profile = UserProfile.model_validate(dict(row))
    if not profile.active:
        raise HTTPException(403, "User account is inactive.")
    if profile.role in ("agency_owner", "agency_staff", "admin", "staff") and temporary_passwords.state(connection, profile.id).expired:
        raise HTTPException(403, temporary_passwords.EXPIRED_MESSAGE)
    return profile


def profile(identity):
    with transaction() as connection:
        return ensure_user(connection, identity)


#: Roles that may use the user and agency administration endpoints. What an Admin may open there is further limited
#: by its module access (app.core.modules), and app.db.admin_users keeps Super Admin accounts out of its reach.
ADMINISTRATION_ROLES = ("super_admin", "admin")


def require_admin(identity):
    result = profile(identity)
    if result.role not in ADMINISTRATION_ROLES:
        raise HTTPException(403, "Agency administration access denied.")
    return identity


def save_profile(identity, email: str | None, display_name: str | None, username: str | None) -> None:
    """Name, email and Cognito username from the user's verified ID token (POST /v1/auth/me/profile)."""
    with transaction() as connection:
        local = ensure_user(connection, identity)
        connection.execute(
            text("UPDATE users SET email=:email, display_name=:name, cognito_username=:username,"
                 " profile_synced_at=now() WHERE id=:id"),
            {"id": local.id, "email": email, "name": display_name, "username": username},
        )


def local_identity(identity):
    with transaction() as connection:
        local = ensure_user(connection, identity)
        agency = (
            connection.execute(
                text(
                    "SELECT a.id AS agency_id,a.name AS agency_name,a.status AS agency_status,p.status AS application_status FROM agency_cognito_assignments x JOIN agencies a ON a.id=x.agency_id LEFT JOIN agency_applications p ON p.agency_id=a.id WHERE x.user_id=:id"
                ),
                {"id": local.id},
            )
            .mappings()
            .one_or_none()
        )
        from app.core.modules import levels_for_role

        return {
            "modules": levels_for_role(connection, local.role),
            "subject": identity.subject,
            "issuer": identity.issuer,
            "client_id": identity.client_id,
            "user_id": local.id,
            "role_id": local.role_id,
            "role": local.role,
            **(
                dict(agency)
                if agency
                else {
                    "agency_id": None,
                    "agency_status": None,
                    "application_status": None,
                }
            ),
        }


def authorize_agency_operation(identity, permission):
    from app.core.authorization import AgencyAuthorization

    with transaction() as connection:
        local = ensure_user(connection, identity)
        if local.role not in ("agency_owner", "agency_staff"):
            raise HTTPException(403, "Booking access denied.")
        agency_id = connection.scalar(
            text(
                "SELECT a.id FROM agency_cognito_assignments x JOIN agencies a ON a.id=x.agency_id JOIN agency_applications p ON p.agency_id=a.id WHERE x.user_id=:id AND a.status='active' AND p.status='approved'"
            ),
            {"id": local.id},
        )
        if not agency_id:
            raise HTTPException(403, "Booking access denied.")
        return AgencyAuthorization(
            issuer=identity.issuer,
            subject=identity.subject,
            agency_id=agency_id,
            permission=permission,
        )
