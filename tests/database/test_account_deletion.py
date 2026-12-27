"""Delete user / delete agency: database records and Cognito sign-in accounts together, Super Admin only."""

from unittest.mock import patch

import pytest
from fastapi import FastAPI, HTTPException
from fastapi.testclient import TestClient
from sqlalchemy import text

from app.api.routes.admin_users import router as users_router
from app.api.routes.agency_admin import router as agencies_router
from app.core.agency_security import require_agency_write
from app.core.authentication import AuthenticatedUser, require_authenticated_user
from app.db.users import ensure_user


def identity(subject):
    return AuthenticatedUser(issuer="https://test.invalid", subject=subject, client_id="testclient")


@pytest.fixture
def setup(database):
    connection, _, _ = database
    ids = {}
    for name, role in (("boss", 3), ("admin", 5), ("owner", 2), ("customer", 1)):
        ids[name] = ensure_user(connection, identity(name)).id
        connection.execute(text("UPDATE users SET role_id=:r, email=:e, cognito_username=:n WHERE id=:id"),
                           {"r": role, "e": f"{name}@test.invalid", "n": name, "id": ids[name]})
    connection.execute(text("INSERT INTO agencies (id, name, status) VALUES ('gone', 'Gone Travels', 'active')"))
    connection.execute(text("INSERT INTO agency_cognito_assignments (agency_id, issuer, subject, user_id)"
                            " VALUES ('gone', 'https://test.invalid', 'owner', :u)"), {"u": ids["owner"]})
    app = FastAPI()
    app.include_router(users_router, prefix="/v1")
    app.include_router(agencies_router, prefix="/v1")
    actor = {"who": identity("boss")}
    app.dependency_overrides[require_authenticated_user] = lambda: actor["who"]
    app.dependency_overrides[require_agency_write] = lambda: actor["who"]
    with TestClient(app) as client, patch("app.core.cognito_admin.delete_user") as cognito:
        yield client, connection, ids, actor, cognito


def audit_row(connection, user_id, entity_type, entity_id):
    connection.execute(text("INSERT INTO finance_audit_log (actor_user_id, actor_role, action, entity_type, entity_id)"
                            " VALUES (:u, 'agency_owner', 'x', :t, :e)"), {"u": user_id, "t": entity_type, "e": entity_id})


def count(connection, table, column, value):
    return connection.scalar(text(f"SELECT count(*) FROM {table} WHERE {column} = :v"), {"v": value})


def delete(client, path):
    return client.post(path + "/delete", json={"reason": "Test account"})


def test_delete_user_removes_record_and_sign_in(setup):
    client, connection, ids, _, cognito = setup
    audit_row(connection, ids["customer"], "user", ids["customer"])  # their own sign-in history is kept
    assert delete(client, f"/v1/admin/users/{ids['customer']}").status_code == 204
    assert count(connection, "users", "id", ids["customer"]) == 0
    assert count(connection, "finance_audit_log", "actor_user_id", ids["customer"]) == 1
    cognito.assert_called_once_with("customer")


def test_only_super_admin_and_never_yourself(setup):
    client, connection, ids, actor, cognito = setup
    assert delete(client, f"/v1/admin/users/{ids['boss']}").status_code == 403
    actor["who"] = identity("admin")
    assert delete(client, f"/v1/admin/users/{ids['customer']}").status_code == 403
    assert delete(client, "/v1/admin/agencies/gone").status_code == 403
    assert count(connection, "agencies", "id", "gone") == 1
    cognito.assert_not_called()


def test_user_with_work_recorded_is_kept(setup):
    client, connection, ids, _, cognito = setup
    audit_row(connection, ids["owner"], "agency", "gone")
    assert delete(client, f"/v1/admin/users/{ids['owner']}").status_code == 409
    assert delete(client, "/v1/admin/agencies/gone").status_code == 409
    assert count(connection, "users", "id", ids["owner"]) == 1
    assert count(connection, "agencies", "id", "gone") == 1
    cognito.assert_not_called()


def test_sign_in_failure_deletes_nothing(setup):
    client, connection, ids, _, cognito = setup
    cognito.side_effect = HTTPException(503, "nothing was deleted")
    assert delete(client, "/v1/admin/agencies/gone").status_code == 503
    assert count(connection, "agencies", "id", "gone") == 1
    assert count(connection, "users", "id", ids["owner"]) == 1


def test_delete_agency_removes_its_users_and_their_sign_in(setup):
    client, connection, ids, _, cognito = setup
    assert delete(client, "/v1/admin/agencies/gone").status_code == 204
    assert count(connection, "agencies", "id", "gone") == 0
    assert count(connection, "users", "id", ids["owner"]) == 0
    cognito.assert_called_once_with("owner")


def test_unknown_sign_in_name_is_refused(setup):
    client, connection, ids, _, cognito = setup
    connection.execute(text("UPDATE users SET cognito_username=NULL WHERE id=:id"), {"id": ids["owner"]})
    assert delete(client, f"/v1/admin/users/{ids['owner']}").status_code == 409
    assert delete(client, "/v1/admin/agencies/gone").status_code == 409
    cognito.assert_not_called()


def test_open_session_cannot_recreate_a_deleted_user(setup):
    client, connection, _, _, _ = setup
    assert delete(client, "/v1/admin/agencies/gone").status_code == 204
    nested = connection.begin_nested()
    with pytest.raises(HTTPException) as refused:
        ensure_user(connection, identity("owner"))
    nested.rollback()
    assert refused.value.status_code == 403
    assert count(connection, "users", "cognito_sub", "owner") == 0
