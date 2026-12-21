from uuid import UUID

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import text
from sqlalchemy.exc import OperationalError

from app.api.routes.admin_users import router
from app.core.authentication import AuthenticatedUser, require_authenticated_user
from app.db.users import ensure_user


@pytest.fixture
def administration(database):
    connection, _, _ = database
    admin = AuthenticatedUser(
        issuer="https://test.invalid", subject="synthetic-admin", client_id="testclient"
    )
    customer = AuthenticatedUser(
        issuer="https://test.invalid",
        subject="synthetic-customer",
        client_id="testclient",
        groups=("super_admin",),
    )
    first, second = ensure_user(connection, admin), ensure_user(connection, customer)
    connection.execute(
        text("UPDATE users SET role_id=3 WHERE id=:id"), {"id": first.id}
    )
    app = FastAPI()
    app.include_router(router, prefix="/v1")
    app.dependency_overrides[require_authenticated_user] = lambda: admin
    with TestClient(app) as client:
        yield client, app, first.id, second.id, customer, connection


def test_admin_user_listing_roles_counts_and_changes(administration):
    client, _, admin, customer, _, _ = administration
    assert len(client.get("/v1/admin/users").json()) == 2
    filtered = client.get("/v1/admin/users?role_id=1")
    assert filtered.status_code == 200
    assert len(filtered.json()) == 1
    assert filtered.json()[0]["role_id"] == 1
    assert client.get("/v1/admin/roles").json() == [
        {"id": 1, "name": "customer"},
        {"id": 2, "name": "agency_owner"},
        {"id": 3, "name": "super_admin"},
        {"id": 4, "name": "staff"},
        {"id": 5, "name": "admin"},
        {"id": 6, "name": "agency_staff"},
    ]
    counts = client.get("/v1/admin/dashboard/overview").json()
    assert counts["user_coverage"] == "local_profiles"
    assert counts["total_users"] == 2 and counts["super_admins"] == 1
    base = f"/v1/admin/users/{customer}"
    assert client.get(base).json()["role"] == "customer"
    response = client.patch(
        base + "/role",
        json={
            "role_id": 3,
            "expected_revision": 1,
            "reason": "Assigned operations administrator",
        },
    )
    assert response.status_code == 200
    assert response.json()["role"] == "super_admin"
    assert (
        client.patch(
            base + "/status",
            json={"active": False, "expected_revision": 1, "reason": "Stale"},
        ).status_code
        == 409
    )
    assert (
        client.patch(
            base + "/status",
            json={"active": False, "expected_revision": 2, "reason": "Access paused"},
        ).status_code
        == 200
    )
    assert len(client.get("/v1/admin/users?active=false").json()) == 1
    assert (
        client.patch(
            base + "/status",
            json={"active": True, "expected_revision": 3, "reason": "Access restored"},
        ).status_code
        == 200
    )
    events = client.get(base + "/history").json()
    assert [event["revision"] for event in events] == [4, 3, 2]
    assert all(str(UUID(event["id"])) == event["id"] for event in events)
    assert all(event["actor_id"] == admin for event in events)


def test_protection_against_self_changes_and_unapproved_owner(administration):
    client, _, admin, customer, _, _ = administration
    assert (
        client.patch(
            f"/v1/admin/users/{admin}/status",
            json={"active": False, "expected_revision": 1, "reason": "Self disable"},
        ).status_code
        == 403
    )
    base = f"/v1/admin/users/{customer}"
    assert (
        client.patch(
            base + "/role",
            json={"role_id": 2, "expected_revision": 1, "reason": "Unapproved"},
        ).status_code
        == 409
    )
    assert (
        client.patch(
            base + "/role",
            json={"role_id": True, "expected_revision": 1, "reason": "Invalid"},
        ).status_code
        == 422
    )
    assert (
        client.patch(
            base + "/status",
            json={"active": "false", "expected_revision": 1, "reason": "Invalid"},
        ).status_code
        == 422
    )
    assert (
        client.patch(
            base + "/status",
            json={"active": False, "expected_revision": 1, "reason": " "},
        ).status_code
        == 422
    )
    assert client.get("/v1/admin/users?limit=101").status_code == 422
    assert client.get("/v1/admin/users?role_id=7").status_code == 422
    assert client.get("/v1/admin/users/invalid").status_code == 422


def test_customer_even_with_admin_group_is_denied(administration):
    client, app, _, customer_id, customer, _ = administration
    app.dependency_overrides[require_authenticated_user] = lambda: customer
    for path in [
        "/users",
        f"/users/{customer_id}",
        f"/users/{customer_id}/history",
        "/roles",
        "/dashboard/overview",
    ]:
        assert client.get("/v1/admin" + path).status_code == 403
    assert (
        client.patch(
            f"/v1/admin/users/{customer_id}/role",
            json={"role_id": 3, "expected_revision": 1, "reason": "Self elevation"},
        ).status_code
        == 403
    )


def test_audit_failure_rolls_back_user_update(administration, monkeypatch):
    client, _, _, customer, _, connection = administration
    execute = connection.execute

    def fail(statement, *args, **kwargs):
        if "INSERT INTO user_admin_events" in str(statement):
            raise OperationalError("private SQL", {}, Exception("private connection"))
        return execute(statement, *args, **kwargs)

    monkeypatch.setattr(connection, "execute", fail)
    response = client.patch(
        f"/v1/admin/users/{customer}/status",
        json={"active": False, "expected_revision": 1, "reason": "Pause"},
    )
    assert response.status_code == 503
    assert "private" not in response.text
    monkeypatch.setattr(connection, "execute", execute)
    result = client.get(f"/v1/admin/users/{customer}").json()
    assert result["active"] is True and result["revision"] == 1


# --- Users & Roles (migration 0042) -------------------------------------------------------------------------------


def _user(connection, subject, role_id, email=None, name=None, username=None):
    identity = AuthenticatedUser(issuer="https://test.invalid", subject=subject, client_id="testclient")
    profile = ensure_user(connection, identity)
    connection.execute(
        text("UPDATE users SET role_id=:role, email=:email, display_name=:name, cognito_username=:username WHERE id=:id"),
        {"role": role_id, "email": email, "name": name, "username": username, "id": profile.id},
    )
    return identity, profile.id


def test_users_list_by_audience_with_names_and_search(administration):
    client, _, admin, _, _, connection = administration
    _user(connection, "s-staff", 4, "sana@travelian.pk", "Sana Staff")
    _user(connection, "s-admin", 5, "adeel@travelian.pk", "Adeel Admin")
    _user(connection, "s-agency", 2, "owner@agency.pk", "Agency Owner Person")
    staff = client.get("/v1/admin/users?audience=staff").json()
    assert {u["role"] for u in staff} == {"super_admin", "admin", "staff"}
    assert [u["display_name"] for u in staff if u["display_name"]] == ["Adeel Admin", "Sana Staff"]
    assert {u["role"] for u in client.get("/v1/admin/users?audience=agency").json()} == {"agency_owner"}
    assert len(client.get("/v1/admin/users?audience=all").json()) == 5
    found = client.get("/v1/admin/users", params={"q": "SANA"}).json()
    assert [u["email"] for u in found] == ["sana@travelian.pk"]
    assert client.get("/v1/admin/users", params={"q": "%"}).json() == []


def test_admin_cannot_touch_super_admin_or_admin_accounts(administration):
    client, app, admin_id, customer_id, _, connection = administration
    admin_identity, admin_user = _user(connection, "s-admin2", 5)
    _, other_admin = _user(connection, "s-admin3", 5)
    _, staff_user = _user(connection, "s-staff2", 4)
    app.dependency_overrides[require_authenticated_user] = lambda: admin_identity
    change = {"expected_revision": 1, "reason": "Promotion"}
    assert client.patch(f"/v1/admin/users/{customer_id}/role", json={**change, "role_id": 3}).status_code == 403
    assert client.patch(f"/v1/admin/users/{customer_id}/role", json={**change, "role_id": 5}).status_code == 403
    assert client.patch(f"/v1/admin/users/{admin_id}/status", json={**change, "active": False}).status_code == 403
    assert client.patch(f"/v1/admin/users/{other_admin}/status", json={**change, "active": False}).status_code == 403
    # travelian#426: Staff is Travelian staff too. An Admin can't give the role or change, disable or reset anyone who has it.
    assert client.patch(f"/v1/admin/users/{customer_id}/role", json={**change, "role_id": 4}).status_code == 403
    assert client.patch(f"/v1/admin/users/{staff_user}/status", json={**change, "active": False}).status_code == 403
    assert client.patch(f"/v1/admin/users/{staff_user}/role", json={**change, "role_id": 1}).status_code == 403
    assert client.post(f"/v1/admin/users/{staff_user}/reset-password", json={"reason": "x"}).status_code == 403
    assert client.post(f"/v1/admin/users/{staff_user}/staff-login/reset-password", json={}).status_code == 403
    assert client.post(f"/v1/admin/users/{staff_user}/staff-login/send-details").status_code == 403
    assert client.post("/v1/admin/staff-logins", json={"email": "n@t.pk", "name": "N", "role": "staff"}).status_code == 403
    assert client.post("/v1/admin/users/invite", json={"email": "n@t.pk", "name": "N", "role": "staff", "reason": "x"}).status_code == 403
    # Customers and agency users stay within an Admin's reach.
    assert client.patch(f"/v1/admin/users/{customer_id}/status", json={**change, "active": False}).status_code == 200
    # Super Admin still can.
    app.dependency_overrides[require_authenticated_user] = lambda: AuthenticatedUser(
        issuer="https://test.invalid", subject="synthetic-admin", client_id="testclient")
    assert client.patch(f"/v1/admin/users/{staff_user}/status", json={**change, "active": False}).status_code == 200
    app.dependency_overrides[require_authenticated_user] = lambda: admin_identity
    # Agency roles need an approved agency (they are added inside their agency).
    assert client.patch(f"/v1/admin/users/{customer_id}/role",
                        json={"expected_revision": 3, "reason": "Agency", "role_id": 6}).status_code == 409
    audit = connection.execute(text(
        "SELECT action, entity_id, before, after, reason FROM finance_audit_log WHERE entity_type='user' ORDER BY id")).mappings().all()
    assert [(row["action"], row["entity_id"]) for row in audit] == [("user_disabled", customer_id), ("user_disabled", staff_user)]
    assert audit[0]["reason"] == "Promotion"


def test_reset_password_calls_cognito_with_the_saved_username_and_is_audited(administration, monkeypatch):
    from app.core import cognito_admin

    client, _, _, customer_id, _, connection = administration
    _, staff_user = _user(connection, "s-staff3", 4, "sana@travelian.pk", "Sana", "sana-username")
    sent = []
    monkeypatch.setattr(cognito_admin, "reset_password", sent.append)
    assert client.post(f"/v1/admin/users/{customer_id}/reset-password", json={"reason": "Forgot"}).status_code == 409
    response = client.post(f"/v1/admin/users/{staff_user}/reset-password", json={"reason": "Forgot password"})
    assert response.status_code == 200 and sent == ["sana-username"]
    row = connection.execute(text(
        "SELECT action, after, reason FROM finance_audit_log WHERE entity_type='user'")).mappings().one()
    assert row["action"] == "user_password_reset" and row["reason"] == "Forgot password"
    assert row["after"] == {"email": "sana@travelian.pk"}


def test_reset_password_without_aws_permission_says_so(administration, monkeypatch):
    from botocore.exceptions import ClientError

    from app.core import cognito_admin

    client, _, _, _, _, connection = administration
    _, staff_user = _user(connection, "s-staff4", 4, username="u4")
    monkeypatch.setattr(cognito_admin.settings, "cognito_issuer", "https://cognito-idp.us-east-1.amazonaws.com/us-east-1_Test1")

    class Refusing:
        def admin_reset_user_password(self, **kwargs):
            raise ClientError({"Error": {"Code": "AccessDeniedException", "Message": "no"}}, "AdminResetUserPassword")

    monkeypatch.setattr(cognito_admin, "admin_client", lambda region: Refusing())
    response = client.post(f"/v1/admin/users/{staff_user}/reset-password", json={"reason": "Forgot"})
    assert response.status_code == 503
    assert response.json() == {"detail": "Password reset isn't set up on the server yet."}
    assert connection.scalar(text("SELECT count(*) FROM finance_audit_log WHERE entity_type='user'")) == 0


def test_role_access_lists_roles_and_changes_are_super_admin_only_and_audited(administration):
    client, app, _, _, _, connection = administration
    roles = client.get("/v1/admin/roles/access").json()
    assert [r["role"] for r in roles] == ["super_admin", "admin", "staff", "agency_owner", "agency_staff"]
    assert roles[0]["locked"] is True and {m["level"] for m in roles[0]["modules"]} == {"edit"}
    staff = {m["module"]: m["level"] for m in roles[2]["modules"]}
    assert [m["label"] for m in roles[2]["modules"]] == [
        "Dashboard", "Bookings", "Customers", "Finance", "Agencies", "Pricing", "Integrations", "Users",
        "Reports", "Website", "System"]
    assert staff["bookings"] == "edit" and staff["users"] == "none"
    new = {**staff, "reports": "edit", "website": "view"}
    assert client.put("/v1/admin/roles/super_admin/access", json={"modules": new}).status_code == 403
    assert client.put("/v1/admin/roles/staff/access", json={"modules": {"bookings": "edit"}}).status_code == 422
    response = client.put("/v1/admin/roles/staff/access", json={"modules": new, "reason": "Reports for staff"})
    assert response.status_code == 200
    assert {m["module"]: m["level"] for m in response.json()["modules"]} == new
    assert client.put("/v1/admin/roles/staff/access", json={"modules": new}).status_code == 409
    row = connection.execute(text(
        "SELECT action, entity_type, entity_id, before, after, reason FROM finance_audit_log WHERE entity_type='role'")).mappings().one()
    assert (row["action"], row["entity_id"]) == ("role_permissions_changed", "staff")
    assert row["before"] == {"reports": "view", "website": "none"} and row["after"] == {"reports": "edit", "website": "view"}
    # An Admin can read roles but not change them.
    admin_identity, _ = _user(connection, "s-admin9", 5)
    app.dependency_overrides[require_authenticated_user] = lambda: admin_identity
    assert client.get("/v1/admin/roles/access").status_code == 200
    assert client.put("/v1/admin/roles/staff/access", json={"modules": staff}).status_code == 403


def test_reset_authenticator_needs_the_right_actor_and_is_audited(administration, monkeypatch):
    from app.core import cognito_admin
    from app.core.config import settings

    client, _, admin_id, customer_id, _, connection = administration
    _, staff_user = _user(connection, "s-mfa1", 4, "mfa@travelian.pk", "Sana", "mfa-username")
    sent = []
    monkeypatch.setattr(cognito_admin, "reset_authenticator", sent.append)
    url = f"/v1/admin/users/{staff_user}/reset-authenticator"
    monkeypatch.setattr(settings, "mfa_enabled", False)
    assert client.post(url, json={"reason": "Lost phone"}).status_code == 409
    monkeypatch.setattr(settings, "mfa_enabled", True)
    assert client.post(f"/v1/admin/users/{customer_id}/reset-authenticator", json={"reason": "x"}).status_code == 409
    assert client.post(f"/v1/admin/users/{admin_id}/reset-authenticator", json={"reason": "x"}).status_code == 403
    assert client.post(url, json={"reason": "Called and confirmed"}).status_code == 200 and sent == ["mfa-username"]
    row = connection.execute(text(
        "SELECT action, after, reason FROM finance_audit_log WHERE action='user_mfa_reset'")).mappings().one()
    assert row["reason"] == "Called and confirmed" and row["after"] == {"email": "mfa@travelian.pk"}
    # An Admin can't reset a Travelian user.
    connection.execute(text("UPDATE users SET role_id=5 WHERE id=:id"), {"id": admin_id})
    assert client.post(url, json={"reason": "x"}).status_code == 403 and len(sent) == 1
