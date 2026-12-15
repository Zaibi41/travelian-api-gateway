import pytest
from fastapi import FastAPI
from fastapi.responses import JSONResponse
from fastapi.testclient import TestClient

from app.api.routes import group_holds as routes
from app.core.agency_user import AgencyViewer, require_booking_user
from app.core.field_visibility import NONE, BackOfficeUser
from app.db import bookings as booking_store
from app.services import group_holds


def client(viewer):
    app = FastAPI()
    app.include_router(routes.router, prefix="/v1")
    app.dependency_overrides[require_booking_user] = lambda: viewer
    return TestClient(app)


AGENCY = AgencyViewer("u1", "agency_owner", NONE, frozenset(), agency_id="ag-1")


def test_an_agency_reaches_only_its_own_group_booking(monkeypatch):
    seen = []
    monkeypatch.setattr(booking_store, "agency_owns", lambda reference, agency_id: seen.append((reference, agency_id)) or reference == "MINE")

    async def read(booking_id, viewer):
        return JSONResponse({"booking_id": booking_id})

    monkeypatch.setattr(group_holds, "read", read)
    api = client(AGENCY)
    assert api.get("/v1/group-ticketing/holds/OTHERS").status_code == 404
    assert api.post("/v1/group-ticketing/holds/OTHERS/price-check").status_code == 404
    assert api.post("/v1/group-ticketing/holds/OTHERS/release").status_code == 404
    assert api.get("/v1/group-ticketing/holds/MINE").status_code == 200
    assert all(agency == "ag-1" for _, agency in seen)


def test_back_office_is_not_scoped(monkeypatch):
    monkeypatch.setattr(booking_store, "agency_owns", lambda *_: pytest.fail("back office must not be scoped"))

    async def read(booking_id, viewer):
        return JSONResponse({"booking_id": booking_id})

    monkeypatch.setattr(group_holds, "read", read)
    assert client(BackOfficeUser("s1", "staff", NONE)).get("/v1/group-ticketing/holds/ANY").status_code == 200


def test_issuing_and_ticket_numbers_stay_back_office_only():
    # These endpoints still depend on require_back_office: an agency token never reaches them.
    from app.core.field_visibility import require_back_office

    deps = {route.path: [d.call for d in route.dependant.dependencies] for route in routes.router.routes}
    for suffix in ("/issue", "/tickets", "/accept-held-price"):
        path = next(p for p in deps if p.endswith(suffix))
        assert require_back_office in deps[path]


def test_a_group_hold_uses_the_callers_saved_people_scope():
    import inspect

    source = inspect.getsource(group_holds._hold)
    assert "owner = agency_id_of(viewer)" in source and "owner = None" not in source
