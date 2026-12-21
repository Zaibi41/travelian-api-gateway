"""travelian#426: Travelian staff sign-ins made by a Super Admin, with a temporary password. Cognito is mocked."""

import json
from types import SimpleNamespace

import pytest
import sqlalchemy as sa
from fastapi import HTTPException
from fastapi.testclient import TestClient

from app.core import cognito_admin, mfa
from app.core.authentication import require_authenticated_user
from app.core.config import settings
from app.db import password_changes, temporary_passwords, users
from app.main import app
from app.services import agency_welcome, staff_logins

pytestmark = pytest.mark.module_access
ISSUER = "https://cognito-idp.us-east-1.amazonaws.com/us-east-1_Test1"
BOSS = SimpleNamespace(issuer=ISSUER, subject="boss", client_id="c")
ADMIN = SimpleNamespace(issuer=ISSUER, subject="deputy", client_id="c")
STAFFER = SimpleNamespace(issuer=ISSUER, subject="clerk", client_id="c")
NEW = SimpleNamespace(issuer=ISSUER, subject="sub-new", client_id="c")


@pytest.fixture
def cognito(database, monkeypatch):
    connection = database[0]
    roles = dict(connection.execute(sa.text("SELECT name, id FROM roles")).all())
    for user, role in (("boss", "super_admin"), ("deputy", "admin"), ("clerk", "staff")):
        connection.execute(sa.text("INSERT INTO users (id, cognito_issuer, cognito_sub, role_id) VALUES (:u, :i, :u, :r)"),
                           {"u": user, "i": ISSUER, "r": roles[role]})
    calls = {"created": [], "reset": [], "mail": []}

    def invite(email, name, temporary=None):
        calls["created"].append((email, name, temporary))
        return "cognito-staff", "sub-new"

    monkeypatch.setattr(cognito_admin, "invite_user", invite)
    monkeypatch.setattr(cognito_admin, "set_temporary_password", lambda username, password: calls["reset"].append((username, password)))
    monkeypatch.setattr(settings, "cognito_issuer", ISSUER)
    monkeypatch.setattr(agency_welcome, "_deliver", lambda to, email: calls["mail"].append((to, email)) and None)
    return calls


def everything_stored(connection) -> str:
    return json.dumps([list(map(str, row)) for table in ("finance_audit_log", "users")
                       for row in connection.execute(sa.text(f"SELECT * FROM {table}"))])


def test_super_admin_creates_staff_password_shown_once_and_stored_nowhere(database, cognito, caplog):
    issued = staff_logins.create(BOSS, "Sana@Travelian.PK", "Sana Khan", "+923001234567", "staff", False, None)
    password = issued["temporary_password"]
    assert cognito["created"] == [("sana@travelian.pk", "Sana Khan", password)] and password.startswith("Trv-")
    assert issued["username"] == "sana@travelian.pk" and issued["email_sent"] is True and issued["sign_in_url"].endswith("/signin")
    to, email = cognito["mail"][0]
    assert to == "sana@travelian.pk" and password not in email.text + email.html and "authenticator" in email.text
    stored = everything_stored(database[0])
    assert password not in stored and password not in caplog.text and "+923001234567" in stored
    user = database[0].execute(sa.text("SELECT r.name, u.display_name FROM users u JOIN roles r ON r.id=u.role_id WHERE u.id=:i"),
                               {"i": issued["user_id"]}).one()
    assert tuple(user) == ("staff", "Sana Khan")


def test_password_in_the_email_only_when_asked_and_resend_has_none(database, cognito):
    issued = staff_logins.create(BOSS, "a@travelian.pk", "A", None, "admin", True, "Hired")
    assert issued["temporary_password"] in cognito["mail"][0][1].text
    assert staff_logins.send_details(BOSS, issued["user_id"]) == {"sent": True, "error": None}
    assert issued["temporary_password"] not in cognito["mail"][1][1].text


def test_only_a_super_admin(database, cognito):
    for who in (ADMIN, STAFFER):
        with pytest.raises(HTTPException) as refused:
            staff_logins.create(who, "x@travelian.pk", "X", None, "staff", False, None)
        assert refused.value.status_code == 403
    assert cognito["created"] == []
    with pytest.raises(HTTPException) as no_reset:
        staff_logins.reset(ADMIN, "clerk", False)
    assert no_reset.value.status_code == 403
    with pytest.raises(HTTPException) as super_target:
        staff_logins.reset(BOSS, "boss", False)
    assert super_target.value.status_code == 409


def test_old_invite_cannot_be_used_by_an_admin_to_add_staff(database, cognito, monkeypatch):
    monkeypatch.setattr(cognito_admin, "invite_user", lambda email, name: ("u", "s"))
    from app.db import admin_users
    with pytest.raises(HTTPException) as refused:
        admin_users.invite(ADMIN, "x@travelian.pk", "X", "staff", None, "why")
    assert refused.value.status_code == 403


def test_existing_account_only_gets_the_role(database, cognito):
    database[0].execute(sa.text("INSERT INTO users (id, cognito_issuer, cognito_sub, role_id, email) VALUES ('c1', :i, 'c1', 1, 'cust@x.pk')"), {"i": ISSUER})
    answer = staff_logins.create(BOSS, "cust@x.pk", "Cust", None, "staff", False, None)
    assert answer["existing_account"] is True and answer["temporary_password"] is None and cognito["created"] == [] and cognito["mail"] == []


def test_update_later_keeps_asking_then_expires_and_reset_works(database, cognito):
    connection = database[0]
    issued = staff_logins.create(BOSS, "sana@travelian.pk", "Sana", None, "staff", False, None)
    assert password_changes.status(NEW)["must_change"] is True
    users.profile(NEW)  # "Update later": the admin works
    http = TestClient(app)
    app.dependency_overrides[require_authenticated_user] = lambda: BOSS
    try:
        [row] = [u for u in http.get("/v1/admin/users?audience=staff").json() if u["user_id"] == issued["user_id"]]
        assert (row["signed_in"], row["temporary_password"]) == (False, "open")
        assert http.post(f"/v1/admin/users/{issued['user_id']}/staff-login/send-details").json() == {"sent": True, "error": None}
    finally:
        app.dependency_overrides.pop(require_authenticated_user, None)
    connection.execute(sa.text("ALTER TABLE finance_audit_log DISABLE TRIGGER USER"))
    connection.execute(sa.text("UPDATE finance_audit_log SET at = at - interval '8 days' WHERE action = :a"), {"a": temporary_passwords.ISSUED})
    with pytest.raises(HTTPException) as expired:
        users.profile(NEW)
    assert expired.value.status_code == 403 and "expired" in expired.value.detail
    fresh = staff_logins.reset(BOSS, issued["user_id"], False)
    assert cognito["reset"] == [("cognito-staff", fresh["temporary_password"])]
    users.profile(NEW)
    password_changes.updated(NEW)
    assert password_changes.status(NEW)["must_change"] is False


def test_authenticator_still_required_for_staff(database, cognito, monkeypatch):
    monkeypatch.setattr(settings, "mfa_enabled", True)
    monkeypatch.setattr(mfa, "enrolled", lambda subject, token: False)
    assert mfa.state(NEW, "staff", "u", "t") == {"enrolled": False, "required": True, "enforced": settings.mfa_staff_enforce}
