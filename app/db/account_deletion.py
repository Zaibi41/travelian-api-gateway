"""Delete a user or an agency for good: the database records and the Cognito sign-in accounts together. Super Admin only.

Anything with bookings, money or other work recorded is refused (the database's foreign keys), so history is kept:
disable the user or block the agency instead. The Cognito accounts are deleted before the database commits, so a
sign-in failure rolls everything back and nothing is shown as deleted. Trying again is safe."""

from fastapi import HTTPException
from sqlalchemy import text
from sqlalchemy.exc import IntegrityError

from app.core import cognito_admin
from app.db.agencies import transaction
from app.db.finance import Actor, audit
from app.db.users import ensure_user

_USER = ("SELECT u.id, u.cognito_sub, u.cognito_username, u.email, u.display_name, r.name AS role"
         " FROM users u JOIN roles r ON r.id = u.role_id")
USER_HAS_RECORDS = ("This user has bookings, money or other work recorded, so they can't be deleted."
                    " Disable them instead.")
AGENCY_HAS_RECORDS = "This agency has {what}, so it can't be deleted. Block it instead."
#: What an agency may not have, with the name shown to the Super Admin.
_AGENCY_RECORDS = (
    ("sub-agencies", "agencies", "parent_agency_id"),
    ("bookings", "bookings", "agency_id"),
    ("ticket sales", "ticket_sale_entries", "agency_id"),
    ("wallet entries", "agency_wallet_entries", "agency_id"),
    ("deposits", "agency_deposits", "agency_id"),
    ("quotations", "quotations", "agency_id"),
    ("saved customers", "saved_people", "owner_agency_id"),
    ("its own sales records", "agency_books_sales", "agency_id"),
    ("its own accounts", "agency_books_accounts", "agency_id"),
)


def _super_admin(connection, identity):
    connection.execute(text("SELECT pg_advisory_xact_lock(73411921)"))
    actor = ensure_user(connection, identity)
    if actor.role != "super_admin":
        raise HTTPException(403, "Only a Super Admin can delete users and agencies.")
    return actor


def _remove_user(connection, actor, user, reason: str) -> None:
    if user["id"] == actor.id:
        raise HTTPException(403, "You can't delete your own account.")
    # Never guess the sign-in name: a wrong one reads as "already gone" and would leave the account behind.
    if not user["cognito_username"]:
        raise HTTPException(409, f"{user['email'] or 'A user'} hasn't signed in since names were added, so their sign-in"
                                 " account isn't known yet. Ask them to sign in once. Nothing was deleted.")
    # The audit log keeps the person's own sign-in entries; anything they did to other records keeps their account.
    if connection.scalar(text(
            "SELECT 1 FROM finance_audit_log WHERE actor_user_id = :id"
            " AND NOT (entity_type = 'user' AND entity_id = :id) LIMIT 1"), {"id": user["id"]}):
        raise HTTPException(409, USER_HAS_RECORDS)
    for statement in ("DELETE FROM agency_cognito_assignments WHERE user_id = :id",
                      "DELETE FROM user_role_events WHERE user_id = :id",
                      "DELETE FROM user_admin_events WHERE user_id = :id",
                      "DELETE FROM user_permissions WHERE user_id = :id",
                      "DELETE FROM users WHERE id = :id"):
        connection.execute(text(statement), {"id": user["id"]})
    # The sign-in id stays in the log: app.db.users refuses it, so a session still open can't recreate the user.
    audit(connection, Actor(actor.id, actor.role), "user_deleted", "user", user["id"],
          before={"email": user["email"], "name": user["display_name"], "role": user["role"], "sub": user["cognito_sub"]},
          reason=reason)


def _delete_sign_in(users) -> None:
    for user in users:
        cognito_admin.delete_user(user["cognito_username"])


def delete_user(identity, user_id, reason: str) -> None:
    with transaction() as connection:
        actor = _super_admin(connection, identity)
        user = connection.execute(text(_USER + " WHERE u.id = :id FOR UPDATE OF u"), {"id": str(user_id)}).mappings().one_or_none()
        if user is None:
            raise HTTPException(404, "User not found.")
        try:
            _remove_user(connection, actor, user, reason)
        except IntegrityError:
            raise HTTPException(409, USER_HAS_RECORDS) from None
        _delete_sign_in([user])


def delete_agency(identity, agency_id: str, reason: str) -> None:
    """The agency, its setup, and its users with their sign-in accounts."""
    with transaction() as connection:
        actor = _super_admin(connection, identity)
        name = connection.scalar(text("SELECT name FROM agencies WHERE id = :id FOR UPDATE"), {"id": agency_id})
        if name is None:
            raise HTTPException(404, "Agency not found.")
        found = [label for label, table, column in _AGENCY_RECORDS
                 if connection.scalar(text(f"SELECT 1 FROM {table} WHERE {column} = :id LIMIT 1"), {"id": agency_id})]
        if found:
            raise HTTPException(409, AGENCY_HAS_RECORDS.format(what=", ".join(found)))
        users = connection.execute(text(
            _USER + " JOIN agency_cognito_assignments x ON x.user_id = u.id WHERE x.agency_id = :id FOR UPDATE OF u"),
            {"id": agency_id}).mappings().all()
        try:
            for user in users:
                _remove_user(connection, actor, user, reason)
            for table in ("agency_cognito_assignments", "agency_applications", "agency_events", "agency_integrations"):
                connection.execute(text(f"DELETE FROM {table} WHERE agency_id = :id"), {"id": agency_id})
            connection.execute(text("DELETE FROM agencies WHERE id = :id"), {"id": agency_id})
        except IntegrityError:
            raise HTTPException(409, AGENCY_HAS_RECORDS.format(what="records")) from None
        audit(connection, Actor(actor.id, actor.role), "agency_deleted", "agency", agency_id,
              before={"name": name, "users": [user["email"] for user in users]}, reason=reason)
        _delete_sign_in(users)
