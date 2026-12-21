"""Issue 378 on the real app (migration 0065): the Access endpoints, who may use them, the audit trail and the snapshot."""

import pytest
from alembic import command
from fastapi.testclient import TestClient
from sqlalchemy import text

from app.core.agency_user import resolve_agency_viewer
from app.core.authentication import require_authenticated_user
from app.core.field_visibility import SEARCH_ROLES, _back_office_user
from app.main import app
from tests.database.test_agency_admin_db import AGENCY, person

pytestmark = [pytest.mark.module_access, pytest.mark.agency_access]


@pytest.fixture
def admin(database):
    connection, _, _ = database
    identity, user_id = person(connection, "acc-admin", 5)
    app.dependency_overrides[require_authenticated_user] = lambda: identity
    try:
        yield TestClient(app), connection, identity
    finally:
        app.dependency_overrides.pop(require_authenticated_user, None)


def add(http, name, **extra):
    return http.post("/v1/admin/agencies", json={**AGENCY, "agency_name": name, **extra}).json()["agency_id"]


def on(answer):
    return sorted(p["code"] for p in answer.json()["providers"] if p["allowed"])


def put(http, agency_id, code, allowed=True):
    return http.put(f"/v1/admin/agencies/{agency_id}/access/{code}", json={"allowed": allowed})


def member(connection, agency_id, subject, role_id):
    identity, user_id = person(connection, subject, role_id)
    connection.execute(text("INSERT INTO agency_cognito_assignments (user_id, agency_id, issuer, subject)"
                            " VALUES (:u, :a, :i, :s)"), {"u": user_id, "a": agency_id, "i": identity.issuer, "s": subject})
    return identity


def test_a_new_agency_has_nothing_and_changes_apply_at_once_and_are_audited(admin):
    http, connection, _ = admin
    agency = add(http, "One")
    sub = add(http, "One Multan", parent_agency_id=agency)
    other = add(http, "Two")
    answer = http.get(f"/v1/admin/agencies/{agency}/access")
    assert answer.status_code == 200 and on(answer) == []
    assert {p["product"] for p in answer.json()["providers"]} == {"flights", "groups", "hotels"}  # no payment gateways
    owner = member(connection, agency, "acc-owner", 2)
    staff = member(connection, agency, "acc-staff", 6)

    def seen(identity):
        return (_back_office_user(identity, SEARCH_ROLES).providers, resolve_agency_viewer(identity).providers)

    assert seen(owner) == (frozenset(), frozenset())
    assert on(put(http, agency, "southair")) == ["southair"]
    put(http, agency, "southair")  # nothing changes: nothing more is logged
    assert seen(owner) == seen(staff) == (frozenset({"southair"}),) * 2
    assert on(http.get(f"/v1/admin/agencies/{sub}/access")) == on(http.get(f"/v1/admin/agencies/{other}/access")) == []
    assert on(put(http, agency, "southair", False)) == [] and seen(owner) == (frozenset(), frozenset())
    rows = connection.execute(text("SELECT action, entity_id, actor_user_id, after FROM finance_audit_log"
                                   " WHERE action LIKE 'agency_provider%' ORDER BY id")).all()
    assert [(r[0], r[1], r[3]) for r in rows] == [
        ("agency_provider_turned_on", agency, {"provider": "southair", "allowed": True}),
        ("agency_provider_turned_off", agency, {"provider": "southair", "allowed": False})]
    assert all(r[2] for r in rows)


def test_only_a_live_provider_of_an_approved_agency_can_be_turned_on(admin):
    http, connection, _ = admin
    agency = add(http, "One")
    assert put(http, agency, "kyte").status_code == 422  # Testing by default
    assert put(http, agency, "payfast").status_code == 404 and put(http, agency, "nobody").status_code == 404
    assert put(http, "missing", "southair").status_code == 404
    connection.execute(text("INSERT INTO supplier_settings (code, status) VALUES ('kyte', 'live')"))
    assert on(put(http, agency, "kyte")) == ["kyte"]
    connection.execute(text("UPDATE supplier_settings SET status = 'testing'"))
    assert on(put(http, agency, "kyte", False)) == []  # turning off is always possible
    connection.execute(text("UPDATE agency_applications SET status = 'pending_review' WHERE agency_id = :a"), {"a": agency})
    assert put(http, agency, "southair").status_code == 409


@pytest.mark.parametrize("role_id, level, read, write", [
    (3, None, 200, 200), (5, None, 200, 200), (5, "view", 200, 403), (4, None, 403, 403), (2, None, 403, 403),
    (6, None, 403, 403), (1, None, 403, 403)])
def test_who_may_see_and_change_access(admin, role_id, level, read, write):
    http, connection, _ = admin
    agency = add(http, "One")
    identity, _ = person(connection, f"acc-{role_id}", role_id)
    if level:
        connection.execute(text("UPDATE role_module_access SET level = :l WHERE role_id = :r AND module = 'b2b'"), {"l": level, "r": role_id})
    app.dependency_overrides[require_authenticated_user] = lambda: identity
    got = (http.get(f"/v1/admin/agencies/{agency}/access").status_code, put(http, agency, "southair").status_code)
    assert got == (read, write)


def test_migration_0065_keeps_existing_agencies_as_they_are_and_leaves_requests_empty(database):
    connection, _, config = database
    command.downgrade(config, "0064_agency_deposits")
    for agency_id, status in (("old", "active"), ("blocked", "suspended"), ("sub", "active"), ("asking", "suspended")):
        connection.execute(text("INSERT INTO agencies (id, name, status, parent_agency_id) VALUES (:i, :i, :s, :p)"),
                           {"i": agency_id, "s": status, "p": "old" if agency_id == "sub" else None})
    for agency_id, status in (("old", "approved"), ("blocked", "approved"), ("sub", "approved"), ("asking", "pending_review")):
        connection.execute(text("INSERT INTO agency_applications (agency_id, status) VALUES (:i, :s)"), {"i": agency_id, "s": status})
    # Stored settings win over the built-in status; switched off is not the same as not allowed.
    connection.execute(text("INSERT INTO supplier_settings (code, status, enabled) VALUES ('kyte', 'live', true),"
                            " ('southair', 'live', false), ('skypass', 'testing', true)"))
    command.upgrade(config, "head")
    rows = {}
    for agency_id, code in connection.execute(text("SELECT agency_id, provider_code FROM agency_provider_access")):
        rows.setdefault(agency_id, set()).add(code)
    today = {"southair", "sooperfare", "kyte", "dhillu_sahi", "al_haider", "ratehawk", "hotelbeds"}
    assert rows == {"old": today, "blocked": today, "sub": today}
    command.downgrade(config, "0064_agency_deposits")
    command.upgrade(config, "head")


def test_the_migrations_provider_list_matches_the_code():
    from importlib import util

    from app.services import suppliers

    spec = util.spec_from_file_location("m0065", "migrations/versions/0065_agency_provider_access.py")
    module = util.module_from_spec(spec)
    spec.loader.exec_module(module)
    later = {"travelian_test", "fsd_ameer_e_millat"}  # added after 0065: they start Testing, so no agency had them to keep
    assert dict(module.PROVIDERS) == {s.code: suppliers.default_status(s.code) for s in suppliers.SUPPLIERS
                                      if s.product != "payments" and s.code not in later}
