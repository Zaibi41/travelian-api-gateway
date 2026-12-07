"""Agencies menu on the real app: add agencies and sub-agencies, the lists, the city, and the agency's people."""

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import text

from app.core.authentication import AuthenticatedUser, require_authenticated_user
from app.db.users import ensure_user
from app.main import app

pytestmark = pytest.mark.module_access
AGENCY = {"agency_name": "Al Haider Travel & Tours", "city": " Lahore ", "contact_name": "Bilal Haider",
          "contact_email": "bilal@alhaider.pk", "contact_phone": "+923001234567"}


def person(connection, subject, role_id, email=None):
    identity = AuthenticatedUser(issuer="https://test.invalid", subject=subject, client_id="testclient")
    local = ensure_user(connection, identity)
    connection.execute(text("UPDATE users SET role_id=:r, email=:e WHERE id=:id"), {"r": role_id, "e": email, "id": local.id})
    return identity, local.id


@pytest.fixture
def agencies(database):
    connection, _, _ = database
    admin, _ = person(connection, "ag-admin", 5)
    app.dependency_overrides[require_authenticated_user] = lambda: admin
    try:
        yield TestClient(app), connection
    finally:
        app.dependency_overrides.pop(require_authenticated_user, None)


def test_add_list_sub_agency_and_city(agencies):
    http, connection = agencies
    created = http.post("/v1/admin/agencies", json=AGENCY)
    assert created.status_code == 201
    agency = created.json()
    assert (agency["city"], agency["agency_status"], agency["application_status"]) == ("Lahore", "active", "approved")
    assert agency["wallet_balance_minor"] == 0 and agency["user_count"] == 0
    assert http.post("/v1/admin/agencies", json={**AGENCY, "agency_name": "al haider travel & TOURS"}).status_code == 409
    sub = http.post("/v1/admin/agencies", json={**AGENCY, "agency_name": "Al Haider Multan", "city": "Multan",
                                                "parent_agency_id": agency["agency_id"]}).json()
    assert sub["parent_agency_name"] == "Al Haider Travel & Tours"
    assert http.post("/v1/admin/agencies", json={**AGENCY, "agency_name": "Deeper", "parent_agency_id": sub["agency_id"]}).status_code == 422
    top = http.get("/v1/admin/agencies/list").json()
    assert [a["agency_name"] for a in top] == ["Al Haider Travel & Tours"] and top[0]["sub_agency_count"] == 1
    subs = http.get("/v1/admin/agencies/list", params={"parent_agency_id": agency["agency_id"]}).json()
    assert [a["agency_name"] for a in subs] == ["Al Haider Multan"]
    assert [a["agency_name"] for a in http.get("/v1/admin/agencies/list", params={"q": "TRAVEL"}).json()] == ["Al Haider Travel & Tours"]
    changed = http.put(f"/v1/admin/agencies/{agency['agency_id']}/city", json={"city": "Karachi", "expected_revision": 1})
    assert changed.json()["city"] == "Karachi"
    assert http.put(f"/v1/admin/agencies/{agency['agency_id']}/city", json={"city": "X", "expected_revision": 1}).status_code == 409
    # The existing Block (suspend) still works on an agency added here.
    blocked = http.post(f"/v1/admin/agencies/{agency['agency_id']}/suspend", json={"expected_revision": 2, "reason": "Unpaid dues"})
    assert blocked.status_code == 200 and blocked.json()["agency_status"] == "suspended"
    actions = [r[0] for r in connection.execute(text("SELECT action FROM finance_audit_log WHERE entity_type='agency' ORDER BY id"))]
    assert actions == ["agency_created", "agency_created", "agency_updated"]


def test_website_sign_ups_are_pending_requests_not_agencies(agencies, monkeypatch):
    from app.db import agencies as agency_store, agency_applications

    http, connection = agencies
    # The sign-up opens its own connection: point it at the test database too (as test_agency_applications does).
    monkeypatch.setattr(agency_applications, "application_engine", agency_store.application_engine)
    applicant, _ = person(connection, "ag-applicant", 1, "owner@newagency.pk")
    app.dependency_overrides[require_authenticated_user] = lambda: applicant
    website = {k: v for k, v in AGENCY.items() if k != "city"}  # the website form has no city
    assert http.post("/v1/agencies", json={**website, "agency_name": "New Agency"}).status_code == 201
    admin, _ = person(connection, "ag-admin", 5)
    app.dependency_overrides[require_authenticated_user] = lambda: admin
    assert http.get("/v1/admin/agencies/list").json() == []
    assert [a["agency_name"] for a in http.get("/v1/admin/agencies/list", params={"view": "requests"}).json()] == ["New Agency"]


def test_agency_users_owner_and_staff(agencies):
    http, connection = agencies
    agency = http.post("/v1/admin/agencies", json=AGENCY).json()
    other = http.post("/v1/admin/agencies", json={**AGENCY, "agency_name": "Other"}).json()
    url = f"/v1/admin/agencies/{agency['agency_id']}/users"
    _, owner = person(connection, "ag-owner", 1, "Bilal@AlHaider.pk")
    _, staff = person(connection, "ag-staff", 1, "sana@alhaider.pk")
    person(connection, "ag-travelian", 4, "ops@travelian.pk")
    add = lambda email, role: http.post(url, json={"email": email, "role": role, "reason": "Joined the agency"})
    assert add("nobody@alhaider.pk", "agency_staff").status_code == 409
    assert add("ops@travelian.pk", "agency_staff").json()["detail"] == "This is a Travelian staff account. Staff can't belong to an agency."
    assert add("bilal@alhaider.pk", "agency_owner").status_code == 200
    listed = add("sana@alhaider.pk", "agency_staff").json()
    assert [(u["email"], u["role"]) for u in listed] == [("Bilal@AlHaider.pk", "agency_owner"), ("sana@alhaider.pk", "agency_staff")]
    assert add("sana@alhaider.pk", "agency_owner").json()[1]["role"] == "agency_owner"  # role changed, still one membership
    other_url = f"/v1/admin/agencies/{other['agency_id']}/users"
    assert http.post(other_url, json={"email": "sana@alhaider.pk", "role": "agency_staff", "reason": "x"}).json()["detail"] == \
        "This person already belongs to another agency."
    assert http.get("/v1/admin/agencies/list").json()[0]["user_count"] == 2
    roles = dict(connection.execute(text("SELECT u.id, r.name FROM users u JOIN roles r ON r.id=u.role_id WHERE u.id IN (:a,:b)"),
                                    {"a": owner, "b": staff}).all())
    assert roles == {owner: "agency_owner", staff: "agency_owner"}


@pytest.mark.parametrize("role, read, write", [(3, 200, 201), (5, 200, 201), (4, 403, 403), (2, 403, 403), (6, 403, 403), (1, 403, 403)])
def test_who_may_manage_agencies(agencies, role, read, write):
    http, connection = agencies
    who, _ = person(connection, f"ag-role-{role}", role)
    app.dependency_overrides[require_authenticated_user] = lambda: who
    assert http.get("/v1/admin/agencies/list").status_code == read
    assert http.post("/v1/admin/agencies", json={**AGENCY, "agency_name": f"A{role}"}).status_code == write
