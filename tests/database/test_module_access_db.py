"""The gateway refuses an admin path when the caller's role lacks that module (Users > Roles), on the real app."""

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import text

from app.core.authentication import AuthenticatedUser, require_authenticated_user
from app.db.users import ensure_user
from app.main import app

pytestmark = pytest.mark.module_access


def _signed_in(connection, subject, role_id):
    identity = AuthenticatedUser(issuer="https://test.invalid", subject=subject, client_id="testclient")
    profile = ensure_user(connection, identity)
    connection.execute(text("UPDATE users SET role_id=:role WHERE id=:id"), {"role": role_id, "id": profile.id})
    app.dependency_overrides[require_authenticated_user] = lambda: identity
    return profile.id


@pytest.fixture
def client(database):
    connection, _, _ = database
    try:
        yield TestClient(app), connection
    finally:
        app.dependency_overrides.pop(require_authenticated_user, None)


def test_staff_without_users_module_is_refused_with_a_clear_message(client):
    http, connection = client
    _signed_in(connection, "m-staff", 4)
    response = http.get("/v1/admin/users")
    assert response.status_code == 403 and response.json() == {"detail": "Your role can't open Users."}


def test_view_only_blocks_changes_but_not_reads(client):
    http, connection = client
    _signed_in(connection, "m-admin", 5)  # admin: integrations "view" by default
    response = http.get("/v1/admin/suppliers/ratehawk/operations")
    assert response.json() != {"detail": "Your role can only view Integrations."}
    connection.execute(text("UPDATE role_module_access SET level='view' WHERE role_id=5 AND module='pricing'"))
    response = http.post("/v1/admin/flight-pricing/rules", json={})
    assert response.status_code == 403 and response.json() == {"detail": "Your role can only view Pricing."}


def test_removing_a_module_closes_it_for_that_role(client):
    http, connection = client
    _signed_in(connection, "m-staff2", 4)
    connection.execute(text("DELETE FROM role_module_access WHERE role_id=4 AND module='customers'"))
    response = http.get("/v1/admin/customers")
    assert response.status_code == 403 and response.json() == {"detail": "Your role can't open Customers & Travelers."}


def test_super_admin_is_never_module_checked(client):
    http, connection = client
    _signed_in(connection, "m-super", 3)
    connection.execute(text("DELETE FROM role_module_access"))
    assert http.get("/v1/admin/users").status_code == 200


def test_auth_me_returns_the_roles_modules(client):
    http, connection = client
    _signed_in(connection, "m-staff3", 4)
    me = http.get("/v1/auth/me").json()
    assert me["role"] == "staff" and me["modules"]["bookings"] == "edit" and "users" not in me["modules"]


@pytest.mark.parametrize("host", ["testserver/v1/auth/me?", "testserver/x#", "testserver?"])
def test_a_crafted_host_header_cannot_skip_the_check(client, host):
    """The check uses the path the router matches, never one rebuilt from the Host header."""
    http, connection = client
    _signed_in(connection, "m-host", 4)
    connection.execute(text("DELETE FROM role_module_access WHERE role_id=4 AND module='customers'"))
    response = http.get("/v1/admin/customers", headers={"Host": host})
    assert response.status_code == 403 and response.json() == {"detail": "Your role can't open Customers & Travelers."}
