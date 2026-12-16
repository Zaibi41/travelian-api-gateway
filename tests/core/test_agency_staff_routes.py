from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.api.routes import agency_staff as routes
from app.api.routes.agency_dashboard import AgencyViewer, require_agency_user
from app.db import agency_staff as store

USER = "11111111-1111-1111-1111-111111111111"


def client(role):
    app = FastAPI()
    app.include_router(routes.router, prefix="/v1")
    app.dependency_overrides[require_agency_user] = lambda: AgencyViewer(user_id="u1", role=role, agency_id="ag-1")
    return TestClient(app)


def test_only_the_owner_manages_staff(monkeypatch):
    monkeypatch.setattr(store, "staff", lambda agency: [])
    monkeypatch.setattr(store, "invite", lambda *a: [])
    monkeypatch.setattr(store, "set_active", lambda *a: [])
    monkeypatch.setattr(store, "reset_password", lambda *a: None)
    staff = client("agency_staff")
    assert staff.get("/v1/agency/staff").status_code == 403
    assert staff.post("/v1/agency/staff", json={"email": "a@b.pk", "name": "A"}).status_code == 403
    assert staff.patch(f"/v1/agency/staff/{USER}/status", json={"active": False}).status_code == 403
    assert staff.post(f"/v1/agency/staff/{USER}/reset-password").status_code == 403
    owner = client("agency_owner")
    assert owner.get("/v1/agency/staff").status_code == 200
    assert owner.post("/v1/agency/staff", json={"email": "a@b.pk", "name": "A"}).status_code == 201
    assert owner.patch(f"/v1/agency/staff/{USER}/status", json={"active": False}).status_code == 200
    assert owner.post(f"/v1/agency/staff/{USER}/reset-password").status_code == 204


def test_the_owner_cannot_choose_the_agency_or_a_role(monkeypatch):
    seen = []
    monkeypatch.setattr(store, "invite", lambda *a: seen.append(a) or [])
    owner = client("agency_owner")
    body = {"email": "a@b.pk", "name": "A", "agency_id": "other", "role": "agency_owner"}
    assert owner.post("/v1/agency/staff", json=body).status_code == 422
    assert seen == []
    owner.post("/v1/agency/staff", json={"email": "a@b.pk", "name": "A"})
    assert seen[0][0] == "ag-1"
