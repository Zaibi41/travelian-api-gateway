"""gateway#92: supplier status and source type on Bookings, their filters, and who gets them."""

from datetime import timedelta

from app.core.field_visibility import NONE, FieldVisibility
from app.services import admin_bookings as service
from tests.core.test_admin_bookings import NOW, STAFF, booking, client, keys


def held(n, hours, **overrides):
    values = dict(status="held", payment_status="unpaid", ticket_status="not_issued", hold_expires_at=NOW + timedelta(hours=hours))
    values.update(overrides)
    return booking(n, **values)


ROWS = [
    held(1, 1, source_type="own_airline_id"),
    held(2, 24, source_type="supplier"),
    held(3, 1, supplier_cancelled=True),
    held(4, -1, status="expired"),
    held(5, 1, pnr=None),
    booking(6, source_type="supplier"),  # ticketed
]


def status(row):
    return service.supplier_status(row, NOW, 2)


def test_what_is_known():
    assert [status(r) for r in ROWS] == ["time_limit_near", "pnr_created", "supplier_cancelled", None, None, "pnr_created"]
    assert status(held(1, 1, product="hotel")) is None
    assert status(held(1, 1, ticket_status="issued")) == "pnr_created"
    assert status(held(1, 1, import_source="legacy_test_csv")) is None
    assert status(held(1, 1, booking_id="TSE-1", ticket_sale_received_minor=0)) is None


def ids(api, **params):
    response = api.get("/v1/admin/bookings", params=params)
    assert response.status_code == 200, response.text
    return sorted(int(i["booking_id"].split("-")[1]) for i in response.json()["items"])


def test_filters_and_fields(monkeypatch):
    api = client(monkeypatch, rows=ROWS)
    assert ids(api, supplier_status="time_limit_near") == [1]
    assert ids(api, supplier_status="supplier_cancelled") == [3]
    assert ids(api, supplier_status="pnr_active") == ids(api, supplier_status="schedule_changed") == []
    assert ids(api, source_type="own_airline_id") == [1]
    assert ids(api, source_type="supplier") == [2, 6]
    assert api.get("/v1/admin/bookings", params={"supplier_status": "x"}).status_code == 422
    assert api.get("/v1/admin/bookings", params={"source_type": "x"}).status_code == 422
    one = api.get("/v1/admin/bookings/TRV-1").json()
    assert (one["source_type"], "supplier_status" in one) == ("own_airline_id", True)


def test_staff_get_the_status_but_not_the_source_type(monkeypatch):
    api = client(monkeypatch, rows=ROWS, viewer=STAFF)
    listed = api.get("/v1/admin/bookings").json()
    detail = api.get("/v1/admin/bookings/TRV-1").json()
    assert "supplier_status" in keys(listed) and "supplier_status" in detail
    assert "source_type" not in keys(listed) | keys(detail)
    assert api.get("/v1/admin/bookings", params={"source_type": "supplier"}).status_code == 403


def test_agencies_get_neither():
    from app.api.routes.agency_bookings import AGENCY_DETAIL_FIELDS

    listed = service.build_list(ROWS, service.BookingListQuery(), NOW, 2, NONE).model_dump(exclude_none=True)
    assert not {"supplier_status", "source_type"} & keys(listed)
    assert not {"supplier_status", "source_type"} & set(AGENCY_DETAIL_FIELDS)
    assert service.build_detail(ROWS[0], NONE).source_type is None


def test_supplier_names_permission_alone_gives_the_source_type():
    assert service.build_detail(ROWS[0], FieldVisibility(supplier_names=True, cost_and_margin=False)).source_type == "own_airline_id"
