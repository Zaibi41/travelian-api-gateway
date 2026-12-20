"""travelian#426: the owner sign-in staff create for an agency, and its temporary password. Cognito is mocked."""

import json
from types import SimpleNamespace

import pytest
import sqlalchemy as sa
from fastapi import HTTPException

from app.core import cognito_admin
from app.db import password_changes, temporary_passwords, users
from app.services import agency_logins, agency_welcome

ISSUER = "https://issuer.test"
ADMIN = SimpleNamespace(issuer=ISSUER, subject="boss", client_id="c")


@pytest.fixture
def cognito(database, monkeypatch):
    connection = database[0]
    roles = dict(connection.execute(sa.text("SELECT name, id FROM roles")).all())
    for user, role in (("boss", "admin"), ("clerk", "staff")):
        connection.execute(sa.text("INSERT INTO users (id, cognito_issuer, cognito_sub, role_id) VALUES (:u, :i, :u, :r)"),
                           {"u": user, "i": ISSUER, "r": roles[role]})
    for agency, email in (("ag-1", "Owner@Nawal.pk"), ("ag-2", None)):
        connection.execute(sa.text("INSERT INTO agencies (id, name, status, contact_name, contact_email) VALUES (:a, :a, 'active', 'Nawal Khan', :e)"),
                           {"a": agency, "e": email})
        connection.execute(sa.text("INSERT INTO agency_applications (agency_id, status) VALUES (:a, 'approved')"), {"a": agency})
    calls = {"created": [], "reset": [], "mail": []}

    def invite(email, name, temporary=None):
        calls["created"].append((email, name, temporary))
        return "cognito-user", "sub-owner"

    monkeypatch.setattr(cognito_admin, "invite_user", invite)
    monkeypatch.setattr(cognito_admin, "set_temporary_password", lambda username, password: calls["reset"].append((username, password)))
    monkeypatch.setattr(agency_logins.settings, "cognito_issuer", ISSUER)
    monkeypatch.setattr(agency_welcome, "_deliver", lambda to, email: calls["mail"].append((to, email)) and None)
    return calls


def owner_identity():
    return SimpleNamespace(issuer=ISSUER, subject="sub-owner", client_id="c")


def everything_stored(connection) -> str:
    return json.dumps([list(map(str, row)) for table in ("finance_audit_log", "users", "agencies", "agency_events")
                       for row in connection.execute(sa.text(f"SELECT * FROM {table}"))])


def test_create_returns_the_password_once_and_stores_it_nowhere(database, cognito, caplog):
    issued = agency_logins.create(ADMIN, "ag-1", False)
    password = issued["temporary_password"]
    assert cognito["created"] == [("owner@nawal.pk", "Nawal Khan", password)]
    assert password.startswith("Trv-") and any(c.isupper() for c in password[4:]) and any(c.isdigit() for c in password)
    assert issued["username"] == "owner@nawal.pk" and issued["email_sent"] is True and issued["sign_in_url"].endswith("/signin")
    to, email = cognito["mail"][0]
    assert to == "owner@nawal.pk" and password not in email.text + email.html and "temporary password" in email.text
    assert password not in everything_stored(database[0]) and password not in caplog.text
    [owner] = agency_logins.owners("ag-1")
    assert (owner["signed_in"], owner["temporary_password"]) == (False, "open")
    assert agency_welcome.status("ag-1")["sent_to"] == "owner@nawal.pk"
    with pytest.raises(HTTPException) as again:
        agency_logins.create(ADMIN, "ag-1", False)
    assert again.value.status_code == 409


def test_password_goes_in_the_email_only_when_asked(database, cognito):
    issued = agency_logins.create(ADMIN, "ag-1", True)
    assert issued["temporary_password"] in cognito["mail"][0][1].text
    assert agency_logins.send_details(ADMIN, "ag-1", issued["user_id"]) == {"sent": True, "error": None}
    assert issued["temporary_password"] not in cognito["mail"][1][1].text


def test_refusals(database, cognito):
    for identity, agency, status in ((SimpleNamespace(issuer=ISSUER, subject="clerk"), "ag-1", 403), (ADMIN, "ag-2", 409), (ADMIN, "nope", 404)):
        with pytest.raises(HTTPException) as refused:
            agency_logins.create(identity, agency, False)
        assert refused.value.status_code == status
    assert cognito["created"] == []


def test_update_later_keeps_asking_until_changed_then_expires(database, cognito):
    connection = database[0]
    issued = agency_logins.create(ADMIN, "ag-1", False)
    assert password_changes.status(owner_identity())["must_change"] is True
    users.profile(owner_identity())  # "Update later": the portal works
    connection.execute(sa.text("UPDATE users SET profile_synced_at = now() + interval '1 minute' WHERE id = :u"), {"u": issued["user_id"]})
    assert agency_logins.owners("ag-1")[0]["signed_in"] is True
    # Seven days later, still not changed: the gateway refuses, and only staff can issue a new one.
    connection.execute(sa.text("ALTER TABLE finance_audit_log DISABLE TRIGGER USER"))
    connection.execute(sa.text("UPDATE finance_audit_log SET at = at - interval '8 days' WHERE action = :a"), {"a": temporary_passwords.ISSUED})
    with pytest.raises(HTTPException) as expired:
        users.profile(owner_identity())
    assert expired.value.status_code == 403 and "expired" in expired.value.detail
    assert password_changes.status(owner_identity())["expired"] is True
    with pytest.raises(HTTPException):
        password_changes.check(owner_identity())
    fresh = agency_logins.reset(ADMIN, "ag-1", issued["user_id"], False)
    assert cognito["reset"] == [("cognito-user", fresh["temporary_password"])] and len(cognito["mail"]) == 1
    assert password_changes.status(owner_identity())["expired"] is False
    password_changes.updated(owner_identity())
    assert password_changes.status(owner_identity())["must_change"] is False
    assert agency_logins.owners("ag-1")[0]["temporary_password"] is None


def test_forgot_password_with_a_code_also_counts_as_changed(database, cognito):
    agency_logins.create(ADMIN, "ag-1", False)
    password_changes.reset_by_code("owner@nawal.pk")
    assert password_changes.status(owner_identity())["must_change"] is False


def test_failed_reset_records_nothing(database, cognito, monkeypatch):
    issued = agency_logins.create(ADMIN, "ag-1", False)
    password_changes.updated(owner_identity())

    def refused(username, password):
        raise HTTPException(503, "Resetting isn't set up on the server yet (AWS permission AdminSetUserPassword).")

    monkeypatch.setattr(cognito_admin, "set_temporary_password", refused)
    with pytest.raises(HTTPException):
        agency_logins.reset(ADMIN, "ag-1", issued["user_id"], False)
    assert password_changes.status(owner_identity())["must_change"] is False
