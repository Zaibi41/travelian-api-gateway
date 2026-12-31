"""gateway#91: Channel, Created by, Travel date, Airline, Route, Trip type and TTL filters on Bookings; Channel and Agency
on the Dashboard."""

from datetime import date, timedelta

import pytest

from app.services import admin_bookings as service
from tests.core.test_admin_bookings import NOW, STAFF, booking, client, keys


def leg(origin, destination, day, airline="Airblue", code="PA", direction="outbound", **extra):
    return {"direction": direction, "origin": origin, "destination": destination, "airline_code": code, "airline_name": airline,
            "flight_number": f"{code}401", "departure_local": f"{day}T10:00", **extra}


def held(n, hours, **overrides):
    values = dict(status="held", payment_status="unpaid", ticket_status="not_issued",
                  hold_expires_at=None if hours is None else NOW + timedelta(hours=hours))
    values.update(overrides)
    return booking(n, **values)


ROWS = [
    # one way, later today, booked by an agency user
    held(1, 1.5, itinerary=[leg("LHE", "DXB", "2026-11-05")], created_by_user_id="u-ag", created_by_name="Sana Agent"),
    # round trip next month, a Travelian staff member without a display name
    held(2, 24, agency_id=None, agency_name=None, created_by_user_id="u-st", created_by_email="staff@travelian.pk",
         itinerary=[leg("KHI", "JED", "2026-12-10", "Saudia", "SV"), leg("JED", "KHI", "2026-12-20", "Saudia", "SV", "return")]),
    # multi-city, website guest
    held(3, 25, agency_id=None, agency_name=None,
         itinerary=[leg("LHE", "DXB", "2026-11-01", leg=1), leg("DXB", "IST", "2026-11-03", leg=2)]),
    held(4, -1),  # past its deadline, flights not recorded
    held(5, None, agency_id="ag-2", agency_name="Lahore Tours"),
    booking(6, hold_expires_at=NOW + timedelta(hours=1)),  # ticketed: no TTL
    # a Ticket Sale Entry: its flight as typed
    booking(7, booking_id="TSE-7", provider=None, agency_id=None, agency_name=None, ticket_sale_received_minor=1_000_000,
            sale_airline="airblue", sale_route="lhe-dxb", sale_travel_date=date(2026, 10, 20), sale_return=False),
]


def ids(api, **params):
    response = api.get("/v1/admin/bookings", params=params)
    assert response.status_code == 200, response.text
    return sorted(int(i["booking_id"].split("-")[1]) for i in response.json()["items"])


@pytest.fixture
def api(monkeypatch):
    from app.api.routes import admin_dashboard as dashboard_routes

    monkeypatch.setattr(dashboard_routes, "ticket_sale_rows", lambda viewer: [])  # the sale row is in ROWS
    return client(monkeypatch, rows=ROWS)


def test_each_filter(api):
    assert ids(api, channel="b2b") == [1, 4, 5, 6]
    assert ids(api, channel="b2c") == [2, 3, 7]
    assert ids(api, created_by="u-st") == [2]
    assert ids(api, airline="airblue") == ids(api, airline="Airblue") == [1, 3, 7]
    assert ids(api, airline="sv") == [2]
    assert ids(api, route="LHE → DXB") == [1, 7]
    assert ids(api, trip_type="one_way") == [1, 7]
    assert ids(api, trip_type="return") == [2]
    assert ids(api, trip_type="multi_city") == [3]
    assert ids(api, ttl="expired") == [4]
    assert ids(api, ttl="under_2h") == [1]
    assert ids(api, ttl="2h_to_24h") == [2]
    assert ids(api, ttl="over_24h") == [3]
    assert ids(api, ttl="no_limit") == [5]
    assert ids(api, channel="b2c", trip_type="one_way") == [7]
    assert api.get("/v1/admin/bookings", params={"channel": "staff"}).status_code == 422
    assert api.get("/v1/admin/bookings", params={"ttl": "soon"}).status_code == 422


def test_date_type_travel_filters_on_the_first_flight(api):
    assert ids(api, date_type="travel") == [1, 2, 3, 4, 5, 6, 7]  # All: no date filter
    assert ids(api, date_type="travel", period="today") == [1]
    assert ids(api, date_type="travel", period="this-month") == [1, 3]
    assert ids(api, date_type="travel", period="this-year") == [1, 2, 3, 7]  # a trip still to come counts
    assert ids(api, date_type="travel", period="last-month") == [7]


def test_travel_period_covers_the_whole_month_and_year():
    def flies(day, period):
        query = service.BookingListQuery(period=period, date_type="travel")
        return service._in_dates(held(9, 1, itinerary=[leg("LHE", "DXB", day)]), query, NOW)

    assert flies("2026-11-30", "this-month") and not flies("2026-12-01", "this-month")
    assert flies("2026-12-31", "this-year") and not flies("2027-01-01", "this-year")
    assert not flies("2026-11-06", "today") and not flies("2026-11-06", "last-week")


def test_columns_options_and_cards(api):
    body = api.get("/v1/admin/bookings").json()
    items = {i["booking_id"]: i for i in body["items"]}
    two = items["TRV-2"]
    assert (two["channel"], two["created_by_name"], two["route"], two["travel_date"], two["trip_type"], two["ttl"]) == (
        "b2c", "staff@travelian.pk", "KHI → JED → KHI", "2026-12-10", "return", "2h_to_24h")
    assert items["TSE-7"]["route"] == "LHE → DXB" and items["TSE-7"]["airline_name"] == "airblue"
    assert "ttl" not in items["TRV-6"] and "route" not in items["TRV-4"] and "created_by_name" not in items["TRV-3"]
    options = body["filter_options"]
    assert options["created_by"] == [{"value": "u-ag", "label": "Sana Agent"}, {"value": "u-st", "label": "staff@travelian.pk"}]
    assert [o["value"] for o in options["airlines"]] == ["airblue", "saudia"]
    assert [o["label"] for o in options["routes"]] == ["KHI → JED → KHI", "LHE → DXB", "LHE → DXB → IST"]
    assert api.get("/v1/admin/bookings", params={"channel": "b2b"}).json()["cards"]["all_bookings"] == 4


def test_staff_without_permissions_can_use_them(monkeypatch):
    body = client(monkeypatch, rows=ROWS[:3], viewer=STAFF).get("/v1/admin/bookings", params={"airline": "saudia"}).json()
    assert body["total"] == 1 and not {"provider", "providers"} & keys(body)


def test_the_agency_list_gets_none_of_the_new_fields():
    from app.core.field_visibility import NONE

    listed = service.build_list(ROWS, service.BookingListQuery(), NOW, 2, NONE).model_dump(exclude_none=True)
    assert not {"channel", "created_by", "created_by_user_id", "created_by_name", "route", "travel_date", "trip_type", "ttl",
                "airlines", "routes"} & keys(listed)


def test_dashboard_channel_and_agency(api):
    total = lambda **p: api.get("/v1/admin/dashboard/summary", params=p).json()["business"]["total_bookings"]  # noqa: E731
    assert (total(), total(channel="b2b"), total(channel="b2c"), total(agency="ag-2"), total(channel="b2c", agency="ag-2")) == (7, 4, 3, 1, 0)
    queue = lambda **p: api.get("/v1/admin/attention-queue", params=p).json()["total"]  # noqa: E731
    pending = lambda **p: api.get("/v1/admin/dashboard/summary", params=p).json()["needs_action"]  # noqa: E731
    for params in ({"channel": "b2b"}, {"channel": "b2c"}, {"agency": "ag-1"}):
        needs = pending(**params)
        assert queue(**params) == needs["payment_pending"] + needs["expiring_holds"] + needs["pending_issuance"]
    assert queue(agency="ag-2") == 0 and queue(channel="b2b") == 1
    agencies = api.get("/v1/admin/dashboard/filter-options").json()["agencies"]
    assert agencies == [{"value": "ag-1", "label": "Karachi Travels"}, {"value": "ag-2", "label": "Lahore Tours"}]
