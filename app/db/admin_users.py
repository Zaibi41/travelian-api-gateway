"""User administration (Users > Users and Users > Roles). Super Admin and Admin; Admin can't touch Super Admin or Admin
accounts or grant those roles. Every change is also written to finance_audit_log (Logs > Audit). The only Cognito
side effect is Reset password (app.core.cognito_admin); nothing here moves money."""

from types import SimpleNamespace
from uuid import uuid4

from fastapi import HTTPException
from sqlalchemy import text

from app.core import cognito_admin
from app.db import temporary_passwords
from app.core.modules import EDITABLE_ROLES, MODULE_LABELS, MODULES
from app.db.agencies import transaction
from app.db.finance import Actor, audit
from app.db.users import ensure_user
from app.schemas.admin_users import UserRecord

_USER = """SELECT u.id AS user_id,u.cognito_issuer,u.cognito_sub,u.role_id,r.name AS role,
    u.active,u.revision,u.created_at,x.agency_id,a.name AS agency_name,u.email,u.display_name
    FROM users u JOIN roles r ON r.id=u.role_id
    LEFT JOIN agency_cognito_assignments x ON x.user_id=u.id
    LEFT JOIN agencies a ON a.id=x.agency_id"""

ROLE_IDS = {"customer": 1, "agency_owner": 2, "super_admin": 3, "staff": 4, "admin": 5, "agency_staff": 6}
ROLE_LABELS = {"customer": "Customer", "agency_owner": "Agency Owner", "super_admin": "Super Admin", "staff": "Travelian Staff",
               "admin": "Admin", "agency_staff": "Agency Staff"}
#: Users > Users filter: Travelian staff (the default) or agency users.
AUDIENCES = {"staff": (3, 5, 4), "agency": (2, 6)}
#: Only a Super Admin may grant these roles or change a user who has one: every Travelian staff role (travelian#426).
#: Applies to creating, re-roling, disabling, enabling and resetting. Admin keeps full reach over agency users and customers.
PROTECTED_ROLE_IDS = (3, 5, 4)
#: These roles need an approved agency assignment (agency users are created inside their agency).
AGENCY_ROLE_IDS = (2, 6)


#: Admin and Staff: signed in yet (null when unknown) and a staff-issued temporary password still to be replaced.
_SIGN_IN = ", CASE WHEN u.profile_synced_at IS DISTINCT FROM u.created_at THEN u.profile_synced_at END AS seen_at, u.profile_synced_at IS NOT NULL AND u.profile_synced_at = u.created_at AS unknown"


_USER_SIGN_IN = _USER.replace(" FROM users u", _SIGN_IN + " FROM users u", 1)


def _records(connection, rows) -> list[UserRecord]:
    """UserRecords, with the sign-in facts of Admin and Staff users (travelian#426)."""
    rows = [dict(row) for row in rows]
    temporary = temporary_passwords.states(connection, [r["user_id"] for r in rows if r["role"] in ("admin", "staff")])
    records = []
    for row in rows:
        seen, unknown = row.pop("seen_at", None), row.pop("unknown", None)
        if row["role"] in ("admin", "staff"):
            state = temporary.get(row["user_id"], temporary_passwords.State())
            row["signed_in"] = True if seen else None if unknown else False
            row["temporary_password"] = ("expired" if state.expired else "open") if state.must_change else None
            row["temporary_password_expires_at"] = state.expires_at
        records.append(UserRecord.model_validate(row))
    return records


def detail(connection, user_id):
    row = (
        connection.execute(text(_USER_SIGN_IN + " WHERE u.id=:id"), {"id": str(user_id)})
        .mappings()
        .one_or_none()
    )
    if row is None:
        raise HTTPException(404, "User not found.")
    return _records(connection, [row])[0]


def get_user(user_id):
    with transaction() as connection:
        return detail(connection, user_id)


def list_users(limit, offset, role_id=None, active=None, audience=None, q=None):
    conditions, params = [], {"limit": limit, "offset": offset}
    if audience in AUDIENCES:
        conditions.append("u.role_id = ANY(:audience)")
        params["audience"] = list(AUDIENCES[audience])
    if q:
        conditions.append("(u.email ILIKE :q OR u.display_name ILIKE :q OR a.name ILIKE :q)")
        params["q"] = "%" + q.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_") + "%"
    if role_id is not None:
        conditions.append("u.role_id=:role")
        params["role"] = role_id
    if active is not None:
        conditions.append("u.active=:active")
        params["active"] = active
    where = " WHERE " + " AND ".join(conditions) if conditions else ""
    with transaction() as connection:
        return _records(connection,
            connection.execute(
                text(
                    _USER_SIGN_IN
                    + where
                    + " ORDER BY u.active DESC, lower(COALESCE(u.display_name, u.email, '')) = '', lower(COALESCE(u.display_name, u.email, '')), u.created_at, u.id"
                    + " LIMIT :limit OFFSET :offset"
                ),
                params,
            ).mappings().all())


def roles():
    with transaction() as connection:
        return (
            connection.execute(text("SELECT id,name FROM roles ORDER BY id"))
            .mappings()
            .all()
        )


def overview():
    # One SQL statement gives all counts from the same database snapshot.
    with transaction() as connection:
        return dict(
            connection.execute(
                text("""SELECT
            count(*) AS total_users,count(*) FILTER (WHERE active) AS active_users,
            count(*) FILTER (WHERE role_id=1) AS customers,
            count(*) FILTER (WHERE role_id=2) AS agency_owners,
            count(*) FILTER (WHERE role_id=3) AS super_admins,
            (SELECT count(*) FROM agencies) AS total_agencies,
            (SELECT count(*) FROM agencies WHERE status='active') AS active_agencies,
            (SELECT count(*) FROM agencies WHERE status='suspended') AS suspended_agencies,
            (SELECT count(*) FROM agency_applications WHERE status='pending_review') AS pending_applications,
            (SELECT count(*) FROM agency_applications WHERE status='rejected') AS rejected_applications
            FROM users""")
            )
            .mappings()
            .one()
        )


def change_user(identity, user_id, body, action):
    with transaction() as connection:
        # Serialize role/status administration and recheck the actor inside the
        # transaction so concurrent demotion cannot use a stale permission.
        connection.execute(text("SELECT pg_advisory_xact_lock(73411921)"))
        actor = ensure_user(connection, identity)
        _require_administrator(actor)
        if actor.id == str(user_id):
            raise HTTPException(403, "Self-modification is not permitted.")
        target = (
            connection.execute(
                text(
                    "SELECT id,role_id,active,revision FROM users WHERE id=:id FOR UPDATE"
                ),
                {"id": str(user_id)},
            )
            .mappings()
            .one_or_none()
        )
        if target is None:
            raise HTTPException(404, "User not found.")
        if target["revision"] != body.expected_revision:
            raise HTTPException(409, "User changed; refresh before retrying.")
        _require_reach(actor, target["role_id"])
        role, active = target["role_id"], target["active"]
        if action == "role_changed":
            role = body.role_id
            _require_reach(actor, role)
            if role in AGENCY_ROLE_IDS and not connection.scalar(
                text(
                    "SELECT 1 FROM agency_cognito_assignments x JOIN agency_applications p ON p.agency_id=x.agency_id WHERE x.user_id=:id AND p.status='approved'"
                ),
                {"id": str(user_id)},
            ):
                raise HTTPException(
                    409,
                    "Agency roles need an approved agency: add the user inside their agency (Agencies).",
                )
        else:
            active = body.active
        if role == target["role_id"] and active == target["active"]:
            raise HTTPException(409, "User already has the requested state.")
        if (
            target["role_id"] == 3
            and target["active"]
            and (role != 3 or not active)
            and connection.scalar(
                text("SELECT count(*) FROM users WHERE role_id=3 AND active")
            )
            <= 1
        ):
            raise HTTPException(
                409, "The last active super administrator must be retained."
            )
        revision = target["revision"] + 1
        params = {
            "id": str(user_id),
            "role": role,
            "active": active,
            "revision": revision,
        }
        connection.execute(
            text(
                "UPDATE users SET role_id=:role,active=:active,revision=:revision,updated_at=now() WHERE id=:id"
            ),
            params,
        )
        connection.execute(
            text(
                "INSERT INTO user_admin_events (id,user_id,actor_id,action,reason,previous_role_id,new_role_id,previous_active,new_active,revision) VALUES (:event,:id,:actor,:action,:reason,:previous_role,:role,:previous_active,:active,:revision)"
            ),
            {
                **params,
                "event": str(uuid4()),
                "actor": actor.id,
                "action": action,
                "reason": body.reason,
                "previous_role": target["role_id"],
                "previous_active": target["active"],
            },
        )
        names = {v: k for k, v in ROLE_IDS.items()}
        audit(
            connection, Actor(actor.id, actor.role),
            "user_role_changed" if action == "role_changed" else ("user_enabled" if active else "user_disabled"),
            "user", str(user_id),
            before={"role": names.get(target["role_id"]), "active": target["active"]},
            after={"role": names.get(role), "active": active},
            reason=body.reason,
        )
        if role != target["role_id"]:
            connection.execute(
                text(
                    "INSERT INTO user_role_events (id,user_id,previous_role_id,new_role_id,reason) VALUES (:event,:id,:previous,:role,:reason)"
                ),
                {
                    "event": str(uuid4()),
                    "id": str(user_id),
                    "previous": target["role_id"],
                    "role": role,
                    "reason": body.reason,
                },
            )
        return detail(connection, user_id)


def history(user_id, limit, offset):
    with transaction() as connection:
        detail(connection, user_id)
        return (
            connection.execute(
                text(
                    "SELECT id,actor_id,action,reason,previous_role_id,new_role_id,previous_active,new_active,revision,created_at FROM user_admin_events WHERE user_id=:id ORDER BY revision DESC LIMIT :limit OFFSET :offset"
                ),
                {"id": str(user_id), "limit": limit, "offset": offset},
            )
            .mappings()
            .all()
        )


def _require_administrator(actor) -> None:
    if actor.role not in ("super_admin", "admin"):
        raise HTTPException(403, "User administration access denied.")


def _require_reach(actor, role_id: int) -> None:
    """Admins can't change Travelian staff accounts (Super Admin, Admin, Staff), or give anyone those roles."""
    if actor.role != "super_admin" and role_id in PROTECTED_ROLE_IDS:
        raise HTTPException(403, "Only a Super Admin can add or change Travelian staff accounts.")


def reset_password(identity, user_id, reason: str):
    """Cognito emails the user a code; they set a new password at their next sign-in. Audited."""
    with transaction() as connection:
        actor = ensure_user(connection, identity)
        _require_administrator(actor)
        target = connection.execute(
            text("SELECT id, role_id, cognito_username, email FROM users WHERE id=:id"), {"id": str(user_id)}
        ).mappings().one_or_none()
        if target is None:
            raise HTTPException(404, "User not found.")
        if actor.id == str(user_id):
            raise HTTPException(403, "Reset your own password from Change password.")
        _require_reach(actor, target["role_id"])
        if not target["cognito_username"]:
            raise HTTPException(409, "This user hasn't signed in since names were added, so their sign-in account isn't known yet. Ask them to sign in once.")
    cognito_admin.reset_password(target["cognito_username"])
    with transaction() as connection:
        audit(connection, Actor(actor.id, actor.role), "user_password_reset", "user", str(user_id),
              after={"email": target["email"]}, reason=reason)
        return detail(connection, user_id)


def reset_authenticator(identity, user_id, reason: str):
    """Lost phone (travelian#383): turns the person's authenticator off so they set it up again. A Super Admin resets
    Travelian staff; a Super Admin or Admin resets agency users, after checking who is asking (the reason). Audited."""
    from app.core import mfa
    from app.core.config import settings

    if not settings.mfa_enabled:
        raise HTTPException(409, "Authenticator sign-in isn't switched on.")
    with transaction() as connection:
        actor = ensure_user(connection, identity)
        _require_administrator(actor)
        target = connection.execute(
            text("SELECT id, role_id, cognito_sub, cognito_username, email FROM users WHERE id=:id"), {"id": str(user_id)}
        ).mappings().one_or_none()
        if target is None:
            raise HTTPException(404, "User not found.")
        if actor.id == str(user_id):
            raise HTTPException(403, "Another Super Admin has to reset your authenticator.")
        if target["role_id"] in AUDIENCES["staff"]:
            if actor.role != "super_admin":
                raise HTTPException(403, "Only a Super Admin can reset a Travelian user's authenticator.")
        elif target["role_id"] not in AGENCY_ROLE_IDS:
            raise HTTPException(409, "Only Travelian and agency users have an authenticator.")
        if not target["cognito_username"]:
            raise HTTPException(409, "This user hasn't signed in since names were added, so their sign-in account isn't known yet. Ask them to sign in once.")
    cognito_admin.reset_authenticator(target["cognito_username"])
    mfa.forget(target["cognito_sub"])
    with transaction() as connection:
        audit(connection, Actor(actor.id, actor.role), "user_mfa_reset", "user", str(user_id),
              after={"email": target["email"]}, reason=reason)
        return detail(connection, user_id)


def _role_access(connection, role: str) -> dict:
    if role == "super_admin":
        return {"role": role, "label": ROLE_LABELS[role], "locked": True, "updated_at": None,
                "modules": [{"module": m, "label": MODULE_LABELS[m], "level": "edit"} for m in MODULES]}
    rows = connection.execute(
        text("SELECT module, level, updated_at FROM role_module_access WHERE role_id=:role"), {"role": ROLE_IDS[role]}
    ).mappings().all()
    levels = {row["module"]: row["level"] for row in rows}
    return {"role": role, "label": ROLE_LABELS[role], "locked": False,
            "updated_at": max((row["updated_at"] for row in rows), default=None),
            "modules": [{"module": m, "label": MODULE_LABELS[m], "level": levels.get(m, "none")} for m in MODULES]}


def role_access():
    with transaction() as connection:
        return [_role_access(connection, role) for role in ("super_admin", *EDITABLE_ROLES)]


def change_role_access(identity, role: str, modules: dict[str, str], reason: str | None):
    """Super Admin only. Replaces the role's module levels; written to the audit log with before and after."""
    if role not in EDITABLE_ROLES:
        raise HTTPException(403 if role == "super_admin" else 404,
                            "Super Admin always has full access." if role == "super_admin" else "Role not found.")
    if set(modules) != set(MODULES):
        raise HTTPException(422, "Send a level for every module.")
    with transaction() as connection:
        connection.execute(text("SELECT pg_advisory_xact_lock(73411922)"))
        actor = ensure_user(connection, identity)
        if actor.role != "super_admin":
            raise HTTPException(403, "Only a Super Admin can change role permissions.")
        before = {m["module"]: m["level"] for m in _role_access(connection, role)["modules"]}
        if before == modules:
            raise HTTPException(409, "Nothing changed.")
        role_id = ROLE_IDS[role]
        connection.execute(text("DELETE FROM role_module_access WHERE role_id=:role"), {"role": role_id})
        for module, level in modules.items():
            if level != "none":
                connection.execute(
                    text("INSERT INTO role_module_access (role_id, module, level, updated_by_user_id)"
                         " VALUES (:role, :module, :level, :actor)"),
                    {"role": role_id, "module": module, "level": level, "actor": actor.id},
                )
        changed = {m for m in MODULES if before[m] != modules[m]}
        audit(connection, Actor(actor.id, actor.role), "role_permissions_changed", "role", role,
              before={m: before[m] for m in sorted(changed)}, after={m: modules[m] for m in sorted(changed)},
              reason=(reason or "").strip() or None)
        return _role_access(connection, role)


STAFF_ROLE_IDS = (3, 5, 4)


def invite(identity, email: str, name: str, role: str, agency_id: str | None, reason: str):
    """Users > Add user, and an agency's Users > Add user. A verified account with this email gets the role; anyone
    else is created in Cognito (an emailed temporary password) and listed straight away. Audited."""
    from app.core.config import settings
    from app.db import agency_admin

    role_id = ROLE_IDS[role]
    email = email.strip().lower()
    with transaction() as connection:
        actor = ensure_user(connection, identity)
        _require_administrator(actor)
        _require_reach(actor, role_id)
        if role_id in AGENCY_ROLE_IDS:
            if not agency_id:
                raise HTTPException(422, "Choose the agency for an agency role.")
            agency = agency_admin._one(connection, agency_id)
            if agency["application_status"] != "approved":
                raise HTTPException(409, "Approve the agency before adding its users.")
        elif agency_id:
            raise HTTPException(422, "Travelian staff roles don't belong to an agency.")
        existing = connection.execute(text("SELECT id, role_id FROM users WHERE lower(email) = :e"), {"e": email}).mappings().all()
    if len(existing) > 1:
        raise HTTPException(409, "More than one account uses this email. Ask Travelian support to merge them first.")
    if existing:
        person = existing[0]
        if role_id in AGENCY_ROLE_IDS:
            agency_admin.add_user(identity, agency_id, email, role, reason)
        else:
            with transaction() as connection:
                if connection.scalar(text("SELECT 1 FROM agency_cognito_assignments WHERE user_id = :u"), {"u": person["id"]}):
                    raise HTTPException(409, "This person belongs to an agency. Agency users can't also be Travelian staff.")
                revision = connection.scalar(text("SELECT revision FROM users WHERE id = :u"), {"u": person["id"]})
            # The same path as Users > Edit: lock, actor recheck, reach on the current and new role, the last active
            # Super Admin rule, the history row and the audit entry.
            return change_user(identity, person["id"], SimpleNamespace(role_id=role_id, expected_revision=revision, reason=reason), "role_changed")
        with transaction() as connection:
            return detail(connection, person["id"])
    username, sub = cognito_admin.invite_user(email, name)
    with transaction() as connection:
        user_id = str(uuid4())
        connection.execute(
            text("INSERT INTO users (id, cognito_issuer, cognito_sub, role_id, email, display_name, cognito_username, profile_synced_at)"
                 " VALUES (:id, :issuer, :sub, :role, :email, :name, :username, now())"),
            {"id": user_id, "issuer": settings.cognito_issuer, "sub": sub, "role": role_id, "email": email, "name": name, "username": username})
        if agency_id:
            connection.execute(text("INSERT INTO agency_cognito_assignments (agency_id, issuer, subject, user_id) VALUES (:a, :i, :s, :u)"),
                               {"a": agency_id, "i": settings.cognito_issuer, "s": sub, "u": user_id})
        audit(connection, Actor(actor.id, actor.role), "user_invited", "user", user_id,
              after={"email": email, "name": name, "role": role, "agency_id": agency_id}, reason=reason)
        return detail(connection, user_id)
