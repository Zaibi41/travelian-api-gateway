"""gateway#88: booking owner and Assign (migration 0086): back office only, logged, on the list, detail and Attention Queue."""

from datetime import datetime, timezone

import pytest
from fastapi import FastAPI, HTTPException
from fastapi.testclient import TestClient
from sqlalchemy import text

from app.api.routes import admin_bookings, admin_dashboard, agency_bookings, agency_dashboard
from app.core.field_visibility import ALL, NONE, BackOfficeUser, require_back_office
from app.db import booking_owners, booking_people
from tests.database.test_booking_people import ACTOR, save

STAFF = BackOfficeUser(ACTOR, "staff", NONE)
AGENT = "u-owner-agent"


def api(viewer=STAFF):
    app = FastAPI()
    app.include_router(admin_bookings.router, prefix="/v1")
    app.include_router(admin_dashboard.router, prefix="/v1")
    if viewer is None:
        def deny():
            raise HTTPException(403, "Back office only.")
        app.dependency_overrides[require_back_office] = deny
    else:
        app.dependency_overrides[require_back_office] = lambda: viewer
    return TestClient(app)


def user(connection, metadata, user_id, name, role="staff", active=True):
    role_id = connection.scalar(text("SELECT id FROM roles WHERE name = :n"), {"n": role})
    connection.execute(metadata.tables["users"].insert().values(
        id=user_id, cognito_issuer="https://t.invalid", cognito_sub=user_id, role_id=role_id, display_name=name, active=active))


def listed(client, reference, **params):
    body = client.get("/v1/admin/bookings", params=params).json()
    return body, next((i for i in body["items"] if i["booking_id"] == reference), None)


def test_assign_shows_the_owner_everywhere_and_logs_it(database):
    connection, metadata, _ = database
    reference = save(connection, metadata)
    user(connection, metadata, AGENT, "Sara Staff")
    user(connection, metadata, "u-second", "Bilal Staff", "super_admin")
    body, item = listed(api(), reference)
    assert body["cards"]["unassigned"] == 1 and "owner" not in item
    assert listed(api(), reference, card="unassigned")[1] is not None

    answer = api().post(f"/v1/admin/bookings/{reference}/assign", json={"user_id": AGENT})
    assert answer.status_code == 200 and answer.json() == {"owner": {"user_id": AGENT, "name": "Sara Staff"}}
    owner = {"user_id": AGENT, "name": "Sara Staff"}
    body, item = listed(api(), reference)
    assert body["cards"]["unassigned"] == 0 and item["owner"] == owner
    assert listed(api(), reference, card="unassigned")[0]["total"] == 0
    assert api().get(f"/v1/admin/bookings/{reference}").json()["owner"] == owner
    queue = api().get("/v1/admin/attention-queue").json()
    assert [i["owner"] for i in queue["items"] if i["booking_id"] == reference] == [owner]

    api().post(f"/v1/admin/bookings/{reference}/assign", json={"user_id": AGENT})  # same owner: not logged again
    api().post(f"/v1/admin/bookings/{reference}/assign", json={"user_id": "u-second"})
    events = [e for e in booking_people.read(reference).events if e.action == "booking_assigned"]
    assert [e.details for e in events] == [{"owner": "Sara Staff"}, {"owner": "Bilal Staff", "previous_owner": "Sara Staff"}]
    assert all(e.actor_user_id == ACTOR for e in events)


def test_remove_owner_is_logged_once(database):
    connection, metadata, _ = database
    reference = save(connection, metadata)
    user(connection, metadata, AGENT, "Sara Staff")
    booking_owners.assign(reference, AGENT, ACTOR)
    assert api().delete(f"/v1/admin/bookings/{reference}/assign").status_code == 204
    body, item = listed(api(), reference)
    assert body["cards"]["unassigned"] == 1 and "owner" not in item
    assert api().delete(f"/v1/admin/bookings/{reference}/assign").status_code == 204  # no owner: not logged again
    events = [e for e in booking_people.read(reference).events if e.action == "booking_unassigned"]
    assert [(e.actor_user_id, e.details) for e in events] == [(ACTOR, {"previous_owner": "Sara Staff"})]
    assert api().delete("/v1/admin/bookings/TRV-NOPE00/assign").status_code == 404
    assert api(None).delete(f"/v1/admin/bookings/{reference}/assign").status_code == 403


@pytest.mark.parametrize("status, payment, hours, waiting", [
    ("cancelled", "unpaid", 5, False), ("expired", "unpaid", -5, False), ("held", "unpaid", -5, False),
    ("held", "unpaid", 5, True), ("held", "paid", -5, True), ("held", "part_paid", -5, True), ("ticket_issued", "paid", -5, True),
])
def test_unassigned_is_only_bookings_that_still_need_work(database, status, payment, hours, waiting):
    connection, metadata, _ = database
    reference = save(connection, metadata)
    connection.execute(text("UPDATE bookings SET booking_status = :s, payment_status = :p,"
                            " hold_expires_at = now() + make_interval(hours => :h) WHERE reference = :r"),
                       {"s": status, "p": payment, "h": hours, "r": reference})
    assert listed(api(), reference)[0]["cards"]["unassigned"] == int(waiting)
    assert (listed(api(), reference, card="unassigned")[1] is not None) is waiting


@pytest.mark.parametrize("target, role, active", [("u-agency", "agency_owner", True), ("u-customer", "customer", True),
                                                  ("u-off", "staff", False), ("u-nobody", None, True)])
def test_only_active_back_office_users_can_own(database, target, role, active):
    connection, metadata, _ = database
    reference = save(connection, metadata)
    if role:
        user(connection, metadata, target, "Not Allowed", role, active)
    assert api().post(f"/v1/admin/bookings/{reference}/assign", json={"user_id": target}).status_code == 422
    assert connection.scalar(text("SELECT owner_user_id FROM bookings WHERE reference = :r"), {"r": reference}) is None
    assert target not in [u["user_id"] for u in api().get("/v1/admin/bookings/assignees").json()["users"]]


def test_unknown_booking_and_non_back_office(database):
    connection, metadata, _ = database
    reference = save(connection, metadata)
    user(connection, metadata, AGENT, "Sara Staff")
    assert api().post("/v1/admin/bookings/TRV-NOPE00/assign", json={"user_id": AGENT}).status_code == 404
    assert api(None).post(f"/v1/admin/bookings/{reference}/assign", json={"user_id": AGENT}).status_code == 403
    assert api(None).get("/v1/admin/bookings/assignees").status_code == 403


def test_agencies_never_get_the_owner(database):
    connection, metadata, _ = database
    reference = save(connection, metadata)
    user(connection, metadata, AGENT, "Sara Staff")
    booking_owners.assign(reference, AGENT, ACTOR)
    connection.execute(text("UPDATE bookings SET fare_breakdown = CAST('{\"booked_minor\": 100, \"discount_minor\": 5}' AS jsonb),"
                            " source_type = 'supplier' WHERE reference = :r"), {"r": reference})
    connection.execute(text("INSERT INTO agencies (id, name, status) VALUES ('ag-88', 'Agency', 'active')"))
    connection.execute(text("UPDATE bookings SET agency_id = 'ag-88' WHERE reference = :r"), {"r": reference})
    app = FastAPI()
    app.include_router(agency_bookings.router, prefix="/v1")
    app.include_router(agency_dashboard.router, prefix="/v1")
    app.dependency_overrides[agency_dashboard.require_agency_user] = lambda: agency_dashboard.AgencyViewer(ACTOR, "agency_owner", "ag-88")
    client = TestClient(app)
    for path in ("/v1/agency/bookings", f"/v1/agency/bookings/{reference}", "/v1/agency/attention-queue"):
        response = client.get(path)
        assert response.status_code == 200 and reference in response.text
        assert "owner" not in response.text.replace("agency_owner", "") and "Sara Staff" not in response.text
        assert "unassigned" not in response.text
        # gateway#92, #102: nor the source type, supplier status or the price as recorded at booking time
        for field in ("source_type", "supplier_status", "booked_price", "discount", "ticket_issued"):
            assert field not in response.text, field
    assert client.get("/v1/agency/bookings", params={"card": "unassigned"}).status_code == 422


def test_owners_unreadable_leaves_them_out(database, monkeypatch):
    connection, metadata, _ = database
    reference = save(connection, metadata)
    monkeypatch.setattr(booking_owners, "read", lambda: None)  # as before migration 0086
    body, item = listed(api(), reference)
    assert "unassigned" not in body["cards"] and "owner" not in item
    assert api().get("/v1/admin/bookings", params={"card": "unassigned"}).status_code == 503


def test_migration_downgrade_and_upgrade(database):
    from alembic import command

    connection, _, config = database
    command.downgrade(config, "0085_sale_date_old_sale")
    assert booking_owners.read() is None
    command.upgrade(config, "head")
    assert booking_owners.read() == {}
