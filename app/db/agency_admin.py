"""Agencies managed in the admin (Agencies menu, migration 0045): add an agency or sub-agency, list them with city and
wallet balance, edit the city, and the people who use an agency (Agency Owner, Agency Staff).

Every change writes agency_events (the agency's history) and finance_audit_log (Logs > Audit).
"""

from __future__ import annotations

from uuid import uuid4

from fastapi import HTTPException
from sqlalchemy import text

from app.db.agencies import transaction
from app.db.finance import Actor, audit
from app.db.users import ensure_user

_LIST = """
SELECT a.id AS agency_id, a.name AS agency_name, a.city, a.parent_agency_id, parent.name AS parent_agency_name,
       a.status AS agency_status, p.status AS application_status, p.submitted_at, a.revision,
       a.contact_name, a.contact_email, a.contact_phone,
       (SELECT count(*) FROM agency_cognito_assignments x WHERE x.agency_id = a.id) AS user_count,
       (SELECT count(*) FROM agencies s WHERE s.parent_agency_id = a.id) AS sub_agency_count,
       {wallet} AS wallet_balance_minor
FROM agencies a JOIN agency_applications p ON p.agency_id = a.id
LEFT JOIN agencies parent ON parent.id = a.parent_agency_id
"""
AGENCY_ROLES = {"agency_owner": 2, "agency_staff": 6}


def _wallets(connection) -> bool:
    return bool(connection.scalar(text("SELECT to_regclass('agency_wallet_entries') IS NOT NULL")))


def _select(connection) -> str:
    wallet = ("(SELECT COALESCE(SUM(e.amount_minor), 0) FROM agency_wallet_entries e WHERE e.agency_id = a.id)"
              if _wallets(connection) else "NULL::bigint")
    return _LIST.format(wallet=wallet)


def _one(connection, agency_id: str) -> dict:
    row = connection.execute(text(_select(connection) + " WHERE a.id = :id"), {"id": agency_id}).mappings().one_or_none()
    if row is None:
        raise HTTPException(404, "Agency not found.")
    return dict(row)


def _actor(connection, identity):
    local = ensure_user(connection, identity)
    return local, Actor(local.id, local.role)


def _event(connection, agency_id: str, action: str, reason: str | None, identity, revision: int) -> None:
    connection.execute(
        text("INSERT INTO agency_events (agency_id, action, reason, actor_issuer, actor_subject, revision)"
             " VALUES (:id, :action, :reason, :issuer, :subject, :revision)"),
        {"id": agency_id, "action": action, "reason": reason, "issuer": identity.issuer, "subject": identity.subject,
         "revision": revision})


def listing(view: str, q: str | None, parent_agency_id: str | None, limit: int, offset: int) -> list[dict]:
    """view "agencies": approved agencies (top level, or one agency's sub-agencies); "requests": website sign-ups
    waiting for a decision."""
    conditions, params = [], {"limit": limit, "offset": offset}
    if view == "requests":
        conditions.append("p.status IN ('pending_review', 'more_information_required')")
    else:
        conditions.append("p.status = 'approved'")
        if parent_agency_id:
            conditions.append("a.parent_agency_id = :parent")
            params["parent"] = parent_agency_id
        else:
            conditions.append("a.parent_agency_id IS NULL")
    if q:
        conditions.append("(a.name ILIKE :q OR a.city ILIKE :q OR a.contact_email ILIKE :q)")
        params["q"] = "%" + q.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_") + "%"
    order = " ORDER BY p.submitted_at, a.id" if view == "requests" else " ORDER BY lower(a.name), a.id"
    with transaction() as connection:
        return [dict(row) for row in connection.execute(
            text(_select(connection) + " WHERE " + " AND ".join(conditions) + order + " LIMIT :limit OFFSET :offset"),
            params).mappings()]


def get(agency_id: str) -> dict:
    with transaction() as connection:
        return _one(connection, agency_id)


def create(identity, body) -> dict:
    with transaction() as connection:
        local, actor = _actor(connection, identity)
        if body.parent_agency_id:
            parent = connection.execute(
                text("SELECT a.parent_agency_id, p.status FROM agencies a JOIN agency_applications p ON p.agency_id = a.id"
                     " WHERE a.id = :id"), {"id": body.parent_agency_id}).mappings().one_or_none()
            if parent is None or parent["status"] != "approved":
                raise HTTPException(422, "Choose an approved agency as the parent.")
            if parent["parent_agency_id"]:
                raise HTTPException(422, "A sub-agency can't have its own sub-agencies.")
        if connection.scalar(text("SELECT 1 FROM agencies WHERE lower(name) = lower(:name)"), {"name": body.agency_name}):
            raise HTTPException(409, "An agency with this name already exists.")
        agency_id = str(uuid4())
        connection.execute(
            text("INSERT INTO agencies (id, name, city, contact_name, contact_email, contact_phone, parent_agency_id,"
                 " created_by_user_id, status) VALUES (:id, :name, :city, :contact_name, :contact_email, :contact_phone,"
                 " :parent, :actor, 'active')"),
            {"id": agency_id, "name": body.agency_name, "city": body.city, "contact_name": body.contact_name,
             "contact_email": body.contact_email, "contact_phone": body.contact_phone, "parent": body.parent_agency_id,
             "actor": local.id})
        connection.execute(text("INSERT INTO agency_applications (agency_id, status) VALUES (:id, 'approved')"), {"id": agency_id})
        _event(connection, agency_id, "created_by_admin", None, identity, 1)
        audit(connection, actor, "agency_created", "agency", agency_id,
              after={"name": body.agency_name, "city": body.city, "parent_agency_id": body.parent_agency_id})
        return _one(connection, agency_id)


def set_city(identity, agency_id: str, city: str | None, expected_revision: int) -> dict:
    with transaction() as connection:
        _, actor = _actor(connection, identity)
        row = connection.execute(text("SELECT city, revision FROM agencies WHERE id = :id FOR UPDATE"), {"id": agency_id}).mappings().one_or_none()
        if row is None:
            raise HTTPException(404, "Agency not found.")
        if row["revision"] != expected_revision:
            raise HTTPException(409, "Agency changed; refresh before retrying.")
        connection.execute(text("UPDATE agencies SET city = :city, revision = revision + 1, updated_at = now() WHERE id = :id"),
                           {"id": agency_id, "city": city})
        _event(connection, agency_id, "profile_updated", None, identity, expected_revision + 1)
        audit(connection, actor, "agency_updated", "agency", agency_id, before={"city": row["city"]}, after={"city": city})
        return _one(connection, agency_id)


_PROFILE_FIELDS = (("agency_name", "name", "Agency name"), ("contact_name", "contact_name", "Contact person"),
                   ("contact_email", "contact_email", "Email"), ("contact_phone", "contact_phone", "Phone"),
                   ("city", "city", "City"))


def change_profile(identity, agency_id: str, body) -> dict:
    """Super Admin edits the agency's details. The contact email and phone are contact details only (people sign in
    with their own accounts, see Users), so no sign-in changes. Email and phone must not belong to another account."""
    with transaction() as connection:
        local, actor = _actor(connection, identity)
        if local.role != "super_admin":
            raise HTTPException(403, "Only a Super Admin can edit agency details.")
        row = connection.execute(
            text("SELECT name, city, contact_name, contact_email, contact_phone, revision FROM agencies WHERE id = :id FOR UPDATE"),
            {"id": agency_id}).mappings().one_or_none()
        if row is None:
            raise HTTPException(404, "Agency not found.")
        if row["revision"] != body.expected_revision:
            raise HTTPException(409, "Agency changed; refresh before retrying.")
        new = {"name": body.agency_name, "city": body.city, "contact_name": body.contact_name,
               "contact_email": str(body.contact_email).strip(), "contact_phone": body.contact_phone}
        changes = [(label, column, row[column], new[column]) for _, column, label in _PROFILE_FIELDS if row[column] != new[column]]
        if not changes:
            return _one(connection, agency_id)
        changed = {column for _, column, _, _ in changes}
        if "name" in changed and connection.scalar(
                text("SELECT 1 FROM agencies WHERE lower(name) = lower(:n) AND id <> :id"), {"n": new["name"], "id": agency_id}):
            raise HTTPException(409, "Another agency already has this name.")
        if "contact_email" in changed and (
                connection.scalar(text("SELECT 1 FROM agencies WHERE lower(contact_email) = lower(:e) AND id <> :id"),
                                  {"e": new["contact_email"], "id": agency_id})
                or connection.scalar(text(
                    "SELECT 1 FROM users u WHERE lower(u.email) = lower(:e) AND NOT EXISTS (SELECT 1 FROM agency_cognito_assignments x"
                    " WHERE x.user_id = u.id AND x.agency_id = :id)"), {"e": new["contact_email"], "id": agency_id})):
            raise HTTPException(409, "Another account already uses this email.")
        if "contact_phone" in changed and connection.scalar(
                text("SELECT 1 FROM agencies WHERE contact_phone = :p AND id <> :id"), {"p": new["contact_phone"], "id": agency_id}):
            raise HTTPException(409, "Another account already uses this phone number.")
        connection.execute(
            text("UPDATE agencies SET name = :name, city = :city, contact_name = :contact_name, contact_email = :contact_email,"
                 " contact_phone = :contact_phone, revision = revision + 1, updated_at = now() WHERE id = :id"),
            {**new, "id": agency_id})
        _event(connection, agency_id, "profile_updated", None, identity, body.expected_revision + 1)
        for label, column, old, value in changes:
            audit(connection, actor, "agency_updated", "agency", agency_id, before={column: old}, after={column: value},
                  reason=f"{label} changed")
        return _one(connection, agency_id)


def users(agency_id: str) -> list[dict]:
    with transaction() as connection:
        _one(connection, agency_id)
        return [dict(row) for row in connection.execute(text(
            "SELECT u.id AS user_id, u.display_name, u.email, r.name AS role, u.active, x.created_at AS added_at"
            " FROM agency_cognito_assignments x JOIN users u ON u.id = x.user_id JOIN roles r ON r.id = u.role_id"
            " WHERE x.agency_id = :id ORDER BY r.name = 'agency_owner' DESC, lower(COALESCE(u.display_name, u.email, ''))"),
            {"id": agency_id}).mappings()]


def add_user(identity, agency_id: str, email: str, role: str, reason: str) -> list[dict]:
    """Adds a person who already has a Travelian account (signed in once) to the agency with one agency role."""
    with transaction() as connection:
        connection.execute(text("SELECT pg_advisory_xact_lock(73411921)"))
        _, actor = _actor(connection, identity)
        agency = _one(connection, agency_id)
        if agency["application_status"] != "approved":
            raise HTTPException(409, "Approve the agency before adding its users.")
        person = connection.execute(
            text("SELECT u.id, u.cognito_issuer, u.cognito_sub, r.name AS role FROM users u JOIN roles r ON r.id = u.role_id"
                 " WHERE lower(u.email) = lower(:email)"), {"email": email}).mappings().all()
        if not person:
            raise HTTPException(409, "No Travelian account uses this email yet. Ask the person to register on the website"
                                     " and sign in once, then add them here.")
        if len(person) > 1:
            raise HTTPException(409, "More than one account uses this email. Ask Travelian support to merge them first.")
        person = person[0]
        if person["role"] in ("super_admin", "admin", "staff"):
            raise HTTPException(409, "This is a Travelian staff account. Staff can't belong to an agency.")
        current = connection.scalar(text("SELECT agency_id FROM agency_cognito_assignments WHERE user_id = :u"), {"u": person["id"]})
        if current and current != agency_id:
            raise HTTPException(409, "This person already belongs to another agency.")
        if not current:
            connection.execute(
                text("INSERT INTO agency_cognito_assignments (agency_id, issuer, subject, user_id) VALUES (:a, :i, :s, :u)"),
                {"a": agency_id, "i": person["cognito_issuer"], "s": person["cognito_sub"], "u": person["id"]})
        role_id = AGENCY_ROLES[role]
        connection.execute(text("UPDATE users SET role_id = :r, revision = revision + 1, updated_at = now() WHERE id = :u"),
                           {"r": role_id, "u": person["id"]})
        connection.execute(
            text("INSERT INTO user_role_events (id, user_id, previous_role_id, new_role_id, reason)"
                 " SELECT gen_random_uuid()::text, :u, (SELECT id FROM roles WHERE name = :old), :r, :reason"),
            {"u": person["id"], "old": person["role"], "r": role_id, "reason": reason})
        audit(connection, actor, "agency_user_added", "agency", agency_id,
              before={"role": person["role"]}, after={"user_id": person["id"], "email": email.lower(), "role": role}, reason=reason)
    return users(agency_id)
