"""Add user (invite) on the real app; Cognito is replaced by a stand-in."""

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import text

from app.core import cognito_admin
from app.core.authentication import AuthenticatedUser, require_authenticated_user
from app.core.config import settings
from app.db.users import ensure_user
from app.main import app

pytestmark = pytest.mark.module_access
ISSUER = "https://cognito-idp.us-east-1.amazonaws.com/us-east-1_Test1"


def person(connection, subject, role_id, email=None):
    identity = AuthenticatedUser(issuer=ISSUER, subject=subject, client_id="testclient")
    local = ensure_user(connection, identity)
    connection.execute(text("UPDATE users SET role_id=:r, email=:e WHERE id=:id"), {"r": role_id, "e": email, "id": local.id})
    return identity, local.id


@pytest.fixture
def invites(database, monkeypatch):
    connection, _, _ = database
    monkeypatch.setattr(settings, "cognito_issuer", ISSUER)
    created = []

    def fake_invite(email, name):
        created.append((email, name))
        return email, f"sub-{len(created)}"

    monkeypatch.setattr(cognito_admin, "invite_user", fake_invite)
    boss, _ = person(connection, "inv-super", 3)
    app.dependency_overrides[require_authenticated_user] = lambda: boss
    try:
        yield TestClient(app), connection, created
    finally:
        app.dependency_overrides.pop(require_authenticated_user, None)


def invite(http, **body):
    return http.post("/v1/admin/users/invite", json={"name": "Sana Khan", "reason": "New hire", **body})


def test_a_new_person_is_invited_and_listed_straight_away(invites):
    http, connection, created = invites
    response = invite(http, email="Sana@Travelian.PK", role="staff")
    assert response.status_code == 201
    user = response.json()
    assert (user["email"], user["display_name"], user["role"]) == ("sana@travelian.pk", "Sana Khan", "staff")
    assert created == [("sana@travelian.pk", "Sana Khan")]
    assert [u["email"] for u in http.get("/v1/admin/users?audience=staff").json()].count("sana@travelian.pk") == 1
    # Their first sign-in finds the same account (same issuer and sub) and keeps the role.
    first = ensure_user(connection, AuthenticatedUser(issuer=ISSUER, subject="sub-1", client_id="testclient"))
    assert (first.id, first.role) == (user["user_id"], "staff")
    row = connection.execute(text("SELECT action, after, reason FROM finance_audit_log WHERE entity_type='user'")).mappings().one()
    assert row["action"] == "user_invited" and row["after"]["role"] == "staff" and row["reason"] == "New hire"


def test_agency_roles_need_an_agency_and_are_added_to_it(invites):
    http, connection, _ = invites
    agency = http.post("/v1/admin/agencies", json={"agency_name": "Al Haider", "contact_name": "Bilal", "contact_email": "b@h.pk",
                                                   "contact_phone": "+923001234567"}).json()
    assert invite(http, email="a@h.pk", role="agency_staff").status_code == 422
    assert invite(http, email="a@h.pk", role="staff", agency_id=agency["agency_id"]).status_code == 422
    assert invite(http, email="a@h.pk", role="agency_staff", agency_id=agency["agency_id"]).status_code == 201
    users = http.get(f"/v1/admin/agencies/{agency['agency_id']}/users").json()
    assert [(u["email"], u["role"]) for u in users] == [("a@h.pk", "agency_staff")]


def test_an_existing_verified_account_gets_the_role_without_a_new_invite(invites):
    http, connection, created = invites
    _, existing = person(connection, "inv-existing", 1, "hanzala@example.pk")
    response = invite(http, email="HANZALA@example.pk", role="staff")
    assert response.status_code == 201 and response.json()["user_id"] == existing and response.json()["role"] == "staff"
    assert created == []


def test_admins_cannot_create_super_admins_or_admins(invites):
    http, connection, created = invites
    admin, _ = person(connection, "inv-admin", 5)
    app.dependency_overrides[require_authenticated_user] = lambda: admin
    for role in ("super_admin", "admin"):
        assert invite(http, email=f"{role}@t.pk", role=role).status_code == 403
    assert invite(http, email="ok@t.pk", role="staff").status_code == 201
    assert created == [("ok@t.pk", "Sana Khan")]


def test_without_the_aws_permission_nothing_is_saved(invites, monkeypatch):
    http, connection, _ = invites
    from fastapi import HTTPException

    def refused(email, name):
        raise HTTPException(503, "Inviting isn't set up on the server yet (AWS permission AdminCreateUser).")

    monkeypatch.setattr(cognito_admin, "invite_user", refused)
    response = invite(http, email="x@t.pk", role="staff")
    assert response.status_code == 503 and "AdminCreateUser" in response.json()["detail"]
    assert connection.scalar(text("SELECT count(*) FROM users WHERE email='x@t.pk'")) == 0


def test_staff_and_agency_roles_cannot_invite(invites):
    http, connection, _ = invites
    for role_id in (4, 2, 6, 1):
        who, _ = person(connection, f"inv-r{role_id}", role_id)
        app.dependency_overrides[require_authenticated_user] = lambda who=who: who
        assert invite(http, email="z@t.pk", role="staff").status_code == 403


def test_inviting_an_existing_super_admin_goes_through_the_role_change_rules(invites):
    """The only active Super Admin can't be demoted through Add user (the same rule as Users > Edit)."""
    http, connection, created = invites
    connection.execute(text("UPDATE users SET email='boss@travelian.pk' WHERE cognito_sub='inv-super'"))
    assert invite(http, email="boss@travelian.pk", role="staff").status_code == 403  # self
    other, _ = person(connection, "inv-super-2", 3)
    app.dependency_overrides[require_authenticated_user] = lambda: other
    connection.execute(text("UPDATE users SET active=false WHERE cognito_sub='inv-super-2'"))
    connection.execute(text("UPDATE users SET active=true WHERE cognito_sub='inv-super-2'"))
    _, target = person(connection, "inv-staff-x", 4, "x@travelian.pk")
    assert invite(http, email="x@travelian.pk", role="admin").json()["role"] == "admin"
    events = connection.scalar(text("SELECT count(*) FROM user_admin_events WHERE user_id = :u"), {"u": target})
    assert events == 1 and created == []
