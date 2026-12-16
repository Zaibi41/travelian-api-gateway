import pytest
import sqlalchemy as sa
from fastapi import HTTPException

from app.core import cognito_admin
from app.db import agency_staff as store


def seed(connection):
    for agency in ("ag-s1", "ag-s2"):
        connection.execute(sa.text("INSERT INTO agencies (id, name, status) VALUES (:id, :id, 'active') ON CONFLICT DO NOTHING"), {"id": agency})
    roles = dict(connection.execute(sa.text("SELECT name, id FROM roles")).all())
    people = [("owner1", "agency_owner", "ag-s1"), ("staff1", "agency_staff", "ag-s1"), ("owner2", "agency_owner", "ag-s2"), ("staff2", "agency_staff", "ag-s2")]
    for user, role, agency in people:
        connection.execute(sa.text("INSERT INTO users (id, cognito_issuer, cognito_sub, role_id, email, display_name, cognito_username) VALUES (:u, 'https://issuer.test', :u, :r, :e, :u, :u)"),
                           {"u": user, "r": roles[role], "e": f"{user}@x.pk"})
        connection.execute(sa.text("INSERT INTO agency_cognito_assignments (agency_id, issuer, subject, user_id) VALUES (:a, 'https://issuer.test', :u, :u)"), {"a": agency, "u": user})


def test_lists_only_the_own_agency(database):
    seed(database[0])
    assert {row["user_id"] for row in store.staff("ag-s1")} == {"owner1", "staff1"}


def test_switch_staff_off_and_on_but_not_owners_self_or_other_agencies(database):
    seed(database[0])
    rows = store.set_active("ag-s1", "owner1", "staff1", False)
    assert [r["active"] for r in rows if r["user_id"] == "staff1"] == [False]
    store.set_active("ag-s1", "owner1", "staff1", True)
    for target, status in (("owner1", 403), ("staff2", 404), ("owner2", 404)):
        with pytest.raises(HTTPException) as refused:
            store.set_active("ag-s1", "owner1", target, False)
        assert refused.value.status_code == status, target
    owner2 = database[0].scalar(sa.text("SELECT active FROM users WHERE id = 'owner2'"))
    assert owner2 is True


def test_invite_creates_agency_staff_in_the_owners_agency_only(database, monkeypatch):
    seed(database[0])
    monkeypatch.setattr(cognito_admin, "invite_user", lambda email, name: ("new-user", "sub-new"))
    monkeypatch.setattr(store.settings, "cognito_issuer", "https://issuer.test")
    rows = store.invite("ag-s1", "owner1", "New.Person@x.pk", "New Person")
    added = next(r for r in rows if r["email"] == "new.person@x.pk")
    assert added["role"] == "agency_staff" and added["active"] is True
    assert "new.person@x.pk" not in {r["email"] for r in store.staff("ag-s2")}
    with pytest.raises(HTTPException) as taken:
        store.invite("ag-s1", "owner1", "staff2@x.pk", "Someone")
    assert taken.value.status_code == 409


def test_reset_password_only_for_own_staff(database, monkeypatch):
    seed(database[0])
    sent = []
    monkeypatch.setattr(cognito_admin, "reset_password", lambda username: sent.append(username))
    store.reset_password("ag-s1", "owner1", "staff1")
    assert sent == ["staff1"]
    with pytest.raises(HTTPException):
        store.reset_password("ag-s1", "owner1", "staff2")
    assert sent == ["staff1"]
