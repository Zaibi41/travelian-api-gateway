"""Admin Bookings list and detail: filters, cards, sample labelling and D23 field visibility."""

from datetime import date, datetime, timedelta
from zoneinfo import ZoneInfo

import pytest
from fastapi import FastAPI, HTTPException
from fastapi.testclient import TestClient

from app.api.routes import admin_bookings as routes
from app.api.routes import admin_dashboard as dashboard_routes
from app.core.field_visibility import ALL, NONE, BackOfficeUser, FieldVisibility, require_back_office, resolve_actions
from app.db import booking_people
from app.db import bookings as booking_store
from app.db.bookings import BookingRow, BookingsUnavailable

PKT = ZoneInfo("Asia/Karachi")
NOW = datetime(2026, 11, 5, 12, 0, tzinfo=PKT)

SUPER_ADMIN = BackOfficeUser("u-1", "super_admin", ALL, resolve_actions("super_admin", set()))
STAFF = BackOfficeUser("u-2", "staff", NONE)
STAFF_NAMES = BackOfficeUser("u-3", "staff", FieldVisibility(supplier_names=True, cost_and_margin=False))
STAFF_COST = BackOfficeUser("u-4", "staff", FieldVisibility(supplier_names=False, cost_and_margin=True))

SUPPLIER_KEYS = {"provider", "providers"}
COST_KEYS = {"supplier_cost", "margin", "supplier_payment", "cost_unknown"}


def booking(n, **overrides):
    values = dict(
        booking_id=f"TRV-{n}", pnr=f"PNR{n}", product="flight", provider="SooperFare", status="ticket_issued",
        payment_status="paid", ticket_status="issued", created_at=NOW - timedelta(hours=n),
        hold_expires_at=None, currency="PKR", total_minor=1_000_000, supplier_cost_minor=900_000,
        agency_id="ag-1", agency_name="Karachi Travels",
    )
    values.update(overrides)
    return BookingRow(**values)


ROWS = [
    booking(1),
    booking(2, status="held", payment_status="unpaid", ticket_status="not_issued", hold_expires_at=NOW + timedelta(minutes=90)),
    booking(3, status="held", payment_status="unpaid", ticket_status="not_issued", hold_expires_at=NOW + timedelta(hours=5)),
    booking(4, status="confirmed", ticket_status="not_issued", provider="AirSial", agency_id="ag-2", agency_name="Lahore Tours",
            hold_expires_at=NOW + timedelta(hours=6)),  # awaiting issuance while its due time is ahead
    booking(5, status="cancelled", payment_status="unpaid", ticket_status="not_issued"),
    booking(8, status="expired", payment_status="unpaid", ticket_status="not_issued", hold_expires_at=NOW - timedelta(hours=1)),
    booking(9, status="held", payment_status="unpaid", ticket_status="not_issued"),  # hold without a deadline
    booking(6, product="hotel", status="confirmed", ticket_status=None, import_source="legacy_test_csv"),
    booking(7, product="tour"),  # retired product: never listed
]


def client(monkeypatch, rows=ROWS, viewer=SUPER_ADMIN, people=None):
    app = FastAPI()
    app.include_router(routes.router, prefix="/v1")
    app.include_router(dashboard_routes.router, prefix="/v1")
    if viewer is None:
        def deny():
            raise HTTPException(403, "Back-office access denied.")
        app.dependency_overrides[require_back_office] = deny
    else:
        app.dependency_overrides[require_back_office] = lambda: viewer

    def read():
        if rows is None:
            raise BookingsUnavailable()
        return rows

    monkeypatch.setattr(booking_store, "list_dashboard_bookings", read)
    monkeypatch.setattr(booking_people, "read", lambda reference: people.get(reference) if people else None)
    monkeypatch.setattr(dashboard_routes, "_now", lambda: NOW)
    monkeypatch.setattr(routes, "_now", lambda: NOW)
    return TestClient(app)


def keys(value):
    """Every key anywhere in a JSON value."""
    if isinstance(value, dict):
        return set(value) | {k for v in value.values() for k in keys(v)}
    if isinstance(value, list):
        return {k for v in value for k in keys(v)}
    return set()


# ---------- list ----------

def test_list_carries_source_sample_label_and_newest_first(monkeypatch):
    body = client(monkeypatch).get("/v1/admin/bookings").json()
    assert body["source"] == "gateway_bookings"
    assert body["contains_sample_data"] is True and body["sample_label"] == "Imported"
    assert [i["booking_id"] for i in body["items"]] == ["TRV-1", "TRV-2", "TRV-3", "TRV-4", "TRV-5", "TRV-6", "TRV-8", "TRV-9"]
    assert [i["sample"] for i in body["items"]] == [False] * 5 + [True] + [False] * 2
    assert body["items"][0]["amount"] == {"amount_minor": 1_000_000, "currency": "PKR"}
    assert body["items"][0]["customer_or_agency"] == "Karachi Travels"
    real = client(monkeypatch, rows=ROWS[:1]).get("/v1/admin/bookings").json()
    assert real["contains_sample_data"] is False


def test_cards_follow_the_filters_and_a_card_filters_the_list(monkeypatch):
    api = client(monkeypatch)
    cards = api.get("/v1/admin/bookings").json()["cards"]
    assert cards == {
        "all_bookings": 8, "confirmed": 2, "on_hold": 2, "cancelled": 2, "unpaid": 3,
        "expiring_soon": 1, "expiring_window_hours": 2, "payment_pending": 1, "awaiting_issuance": 1,
    }
    # Cards count the rows in the current filters (spec 7).
    held = api.get("/v1/admin/bookings", params={"booking_status": "held"}).json()["cards"]
    assert held["all_bookings"] == 3 and held["on_hold"] == 2 and held["cancelled"] == 0 and held["unpaid"] == 3
    agency = api.get("/v1/admin/bookings", params={"agency": "ag-2"}).json()["cards"]
    assert agency["all_bookings"] == 1 and agency["confirmed"] == 1
    # A card lists exactly the rows it counts, and doesn't change the other cards.
    ids = lambda card, **p: [i["booking_id"] for i in api.get("/v1/admin/bookings", params={"card": card, **p}).json()["items"]]
    assert ids("on_hold") == ["TRV-2", "TRV-3"]  # TRV-9 has no deadline
    assert ids("cancelled") == ["TRV-5", "TRV-8"]  # cancelled or expired
    assert ids("unpaid") == ["TRV-2", "TRV-3", "TRV-9"]
    assert ids("expiring_soon") == ["TRV-2"]
    assert ids("confirmed") == ["TRV-4", "TRV-6"]
    picked = api.get("/v1/admin/bookings", params={"card": "unpaid"}).json()
    assert picked["cards"] == cards and picked["total"] == cards["unpaid"]
    assert ids("unpaid", agency="ag-2") == []
    assert api.get("/v1/admin/bookings", params={"card": "everything"}).status_code == 422
    flights = api.get("/v1/admin/bookings", params={"product": "flight"}).json()["cards"]
    assert flights["all_bookings"] == 7 and flights["awaiting_issuance"] == 1 and flights["hold_deadlines"] == 2
    assert ids("awaiting_issuance", product="flight") == ["TRV-4"]
    group = api.get("/v1/admin/bookings", params={"product": "group"}).json()["cards"]
    assert group["hold_deadlines"] is not None and group["awaiting_issuance"] == 0
    hotels = api.get("/v1/admin/bookings", params={"product": "hotel"}).json()["cards"]
    assert hotels["all_bookings"] == 1 and "awaiting_issuance" not in hotels


def test_flights_cards_match_the_dashboard_needs_action_cards(monkeypatch):
    """Each dashboard needs-action card opens Bookings > Flights with one card picked: same rule, same count."""
    api = client(monkeypatch)
    for extra in ({}, {"provider": "sooperfare"}):
        needs = api.get("/v1/admin/dashboard/summary", params=extra).json()["needs_action"]
        flights = api.get("/v1/admin/bookings", params={"product": "flight", **extra}).json()
        cards = flights["cards"]
        assert cards["awaiting_issuance"] == needs["pending_issuance"]
        assert cards["payment_pending"] == needs["payment_pending"]
        assert cards["expiring_soon"] == needs["expiring_holds"]
        assert cards["expiring_window_hours"] == needs["expiring_window_hours"]
        assert cards["unknown_issuance"] == needs["unknown_issuance"]
        for card, count in (("awaiting_issuance", "pending_issuance"), ("payment_pending", "payment_pending"), ("expiring_soon", "expiring_holds"),
                            ("unknown_issuance", "unknown_issuance")):
            picked = api.get("/v1/admin/bookings", params={"product": "flight", "card": card, **extra}).json()
            assert picked["total"] == needs[count]
    assert api.get("/v1/admin/bookings").json()["cards"]["payment_pending"] == needs["payment_pending"]


def _unpaid(n, product="flight", hours=5, **overrides):
    return booking(n, product=product, status="held", payment_status="unpaid", ticket_status="not_issued",
                   hold_expires_at=NOW + timedelta(hours=hours), **overrides)


def _sale(n, product, **overrides):
    """A Ticket Sale Entry row with money still to collect (app.db.finance_ops.dashboard_rows)."""
    values = dict(booking_id=f"TSE-{n}", product=product, provider=None, status="ticket_issued", payment_status="unpaid",
                  ticket_status="issued", ticket_sale_received_minor=0)
    return booking(n, **{**values, **overrides})


#: One Payment pending record of every type, by product.
PENDING = {
    "flight": [_unpaid(20), _sale(30, "flight")],
    "group": [_unpaid(21, "group"), _unpaid(24, "group", hours=1), _sale(31, "group", payment_status="partly_paid", ticket_sale_received_minor=1)],
    "hotel": [booking(22, product="hotel", status="pending_payment", payment_status="unpaid", ticket_status="not_issued",
                      hold_expires_at=NOW + timedelta(hours=5))],
    "umrah": [_unpaid(23, "umrah")],
}


@pytest.mark.parametrize("record", [row for rows in PENDING.values() for row in rows], ids=lambda r: f"{r.product}-{r.booking_id}")
def test_payment_pending_counts_and_lists_each_record_type(monkeypatch, record):
    """travelian#368: whatever the record is, the card counts it and both lists it opens show it."""
    api = client(monkeypatch, rows=[record])
    assert api.get("/v1/admin/dashboard/summary").json()["needs_action"]["payment_pending"] == 1
    for params in ({}, {"product": record.product}):
        body = api.get("/v1/admin/bookings", params={"card": "payment_pending", **params}).json()
        assert body["cards"]["payment_pending"] == 1 and [i["booking_id"] for i in body["items"]] == [record.booking_id]


def test_every_dashboard_card_equals_the_list_it_opens(monkeypatch):
    """Card links (frontend src/lib/admin-dashboard/links.ts): Payment pending opens the Product filter's tab (All: All
    Bookings); the other cards open Flights."""
    holds = [_unpaid(40, hours=1), _unpaid(41, "group", hours=1),
             # An on-hold Ticket Sale Entry near its ticketing deadline: an expiring hold on the card and in the list alike.
             _sale(42, "flight", status="held", ticket_status="not_issued", hold_expires_at=NOW + timedelta(hours=1))]
    api = client(monkeypatch, rows=ROWS + [row for rows in PENDING.values() for row in rows] + holds)
    get = lambda path, **params: api.get(path, params=params).json()  # noqa: E731
    for product, expected in ((None, 9), ("flight", 3), ("group", 4)):
        filters = {"product": product} if product else {}
        needs = get("/v1/admin/dashboard/summary", **filters)["needs_action"]
        listed = get("/v1/admin/bookings", card="payment_pending", **filters)
        assert needs["payment_pending"] == listed["total"] == listed["cards"]["payment_pending"] == expected
    needs = get("/v1/admin/dashboard/summary")["needs_action"]
    assert needs["expiring_holds"] == 3  # TRV-2, TRV-40 and TSE-42
    for card, count in (("awaiting_issuance", "pending_issuance"), ("expiring_soon", "expiring_holds"), ("unknown_issuance", "unknown_issuance")):
        assert get("/v1/admin/bookings", card=card, product="flight")["total"] == needs[count]


def test_filters(monkeypatch):
    api = client(monkeypatch)
    ids = lambda **p: [i["booking_id"] for i in api.get("/v1/admin/bookings", params=p).json()["items"]]
    assert ids(q="pnr4") == ["TRV-4"]
    assert ids(q="trv-2") == ["TRV-2"]
    assert ids(booking_status="held") == ["TRV-2", "TRV-3", "TRV-9"]
    assert ids(payment_status="unpaid") == ["TRV-2", "TRV-3", "TRV-5", "TRV-8", "TRV-9"]
    assert ids(issuance_status="issued") == ["TRV-1"]
    assert ids(agency="ag-2") == ["TRV-4"]
    assert ids(provider="airsial") == ["TRV-4"]
    assert ids(period="today", date_type="created") == ["TRV-1", "TRV-2", "TRV-3", "TRV-4", "TRV-5", "TRV-6", "TRV-8", "TRV-9"]
    page = api.get("/v1/admin/bookings", params={"limit": 2, "offset": 2}).json()
    assert page["total"] == 8 and [i["booking_id"] for i in page["items"]] == ["TRV-3", "TRV-4"]


def test_list_validates_input(monkeypatch):
    api = client(monkeypatch)
    for params in ({"product": "tour"}, {"period": "forever"}, {"booking_status": "lost"},
                   {"date_type": "expiry"}, {"limit": 0}, {"limit": 201}, {"offset": -1}):
        assert api.get("/v1/admin/bookings", params=params).status_code == 422, params


def test_filter_options(monkeypatch):
    options = client(monkeypatch).get("/v1/admin/bookings").json()["filter_options"]
    assert options["agencies"] == [{"value": "ag-1", "label": "Karachi Travels"}, {"value": "ag-2", "label": "Lahore Tours"}]
    assert options["providers"] == [{"value": "airsial", "label": "AirSial"}, {"value": "sooperfare", "label": "SooperFare"}]


# ---------- detail ----------

def test_detail_for_super_admin_has_fare_cost_margin_and_supplier_payment(monkeypatch):
    body = client(monkeypatch).get("/v1/admin/bookings/TRV-2").json()
    assert body["source"] == "gateway_bookings" and body["sample"] is False and "sample_label" not in body
    assert body["statuses"] == {"booking": "held", "payment": "unpaid", "issuance": "not_issued"}
    assert body["provider"] == "SooperFare"
    assert body["fare"] == {
        "billable_price": {"amount_minor": 1_000_000, "currency": "PKR"},
        "supplier_cost": {"amount_minor": 900_000, "currency": "PKR"},
        "margin": {"amount_minor": 100_000, "currency": "PKR"},
    }
    assert body["supplier_payment"]["amount_due"] == {"amount_minor": 900_000, "currency": "PKR"}
    assert body["deadline"] == body["supplier_payment"]["hold_deadline"]
    assert body["sections_not_available"] == ["itinerary", "passengers", "payments", "tickets", "servicing", "audit"]


def test_detail_sample_label_404_and_retired(monkeypatch):
    api = client(monkeypatch)
    sample = api.get("/v1/admin/bookings/TRV-6").json()
    assert sample["sample"] is True and sample["sample_label"] == "Imported"
    assert api.get("/v1/admin/bookings/NOPE").status_code == 404
    assert api.get("/v1/admin/bookings/TRV-7").status_code == 404  # retired product


def test_unknown_cost_is_omitted_not_zero(monkeypatch):
    body = client(monkeypatch, rows=[booking(1, supplier_cost_minor=None)]).get("/v1/admin/bookings/TRV-1").json()
    assert "supplier_cost" not in body["fare"] and "margin" not in body["fare"]
    assert "amount_due" not in body["supplier_payment"]
    assert body["fare"]["cost_unknown"] is True


def test_imported_booking_with_cost_equal_to_total_shows_cost_and_profit_as_unknown(monkeypatch):
    imported = booking(1, supplier_cost_minor=1_000_000, import_source="legacy_test_csv")
    body = client(monkeypatch, rows=[imported]).get("/v1/admin/bookings/TRV-1").json()
    assert body["fare"]["cost_unknown"] is True and "margin" not in body["fare"] and "supplier_cost" not in body["fare"]
    staff = client(monkeypatch, rows=[imported], viewer=STAFF).get("/v1/admin/bookings/TRV-1").json()
    assert "cost_unknown" not in staff["fare"]
    real = client(monkeypatch, rows=[booking(1, supplier_cost_minor=1_000_000)]).get("/v1/admin/bookings/TRV-1").json()
    assert real["fare"]["margin"]["amount_minor"] == 0 and "cost_unknown" not in real["fare"]  # a real booking at cost


# ---------- D23 visibility ----------

def test_plain_staff_never_receive_supplier_cost_or_margin(monkeypatch):
    api = client(monkeypatch, viewer=STAFF)
    listing = api.get("/v1/admin/bookings").json()
    detail = api.get("/v1/admin/bookings/TRV-2").json()
    for body in (listing, detail):
        assert not keys(body) & (SUPPLIER_KEYS | COST_KEYS)
    raw = api.get("/v1/admin/bookings").text + api.get("/v1/admin/bookings/TRV-4").text
    assert "SooperFare" not in raw and "AirSial" not in raw and "900000" not in raw
    assert api.get("/v1/admin/bookings", params={"provider": "airsial"}).status_code == 403


def test_grants_are_independent(monkeypatch):
    names = client(monkeypatch, viewer=STAFF_NAMES)
    body = names.get("/v1/admin/bookings/TRV-2").json()
    assert body["provider"] == "SooperFare" and not keys(body) & COST_KEYS
    assert "providers" in names.get("/v1/admin/bookings").json()["filter_options"]
    assert names.get("/v1/admin/bookings", params={"provider": "airsial"}).status_code == 200

    cost = client(monkeypatch, viewer=STAFF_COST)
    body = cost.get("/v1/admin/bookings/TRV-2").json()
    assert "provider" not in body and body["fare"]["margin"]["amount_minor"] == 100_000
    assert "supplier_payment" in body
    assert not keys(cost.get("/v1/admin/bookings").json()) & SUPPLIER_KEYS


@pytest.mark.parametrize("path", ["/v1/admin/bookings", "/v1/admin/bookings/TRV-1"])
def test_agency_and_customer_roles_are_refused_and_reads_fail_closed(monkeypatch, path):
    assert client(monkeypatch, viewer=None).get(path).status_code == 403
    assert client(monkeypatch, rows=None).get(path).status_code == 503


PEOPLE = booking_people.People(
    customer=booking_people.Customer("Test", "Customer", "92", "3001234567", "ops@example.invalid"),
    travelers=[booking_people.Traveler(position=0, passenger_type="ADT", title="MR", first_name="Test", last_name="Passenger", id_type="PSPT",
                                       document_country="PAK", nationality="PAK", document_expiry=date(2027, 1, 15), infant_of_position=None,
                                       date_of_birth=date(1990, 1, 31), document_number="AB1234567")],
    events=[booking_people.AuditEvent("hold_created", "u-1", NOW, {"label": "UAT test data", "pnr": "PNR2"}, "super_admin", "Sample Person")],
)


def test_detail_shows_the_customer_full_passenger_identity_and_audit_to_every_back_office_viewer(monkeypatch):
    for viewer in (STAFF, STAFF_COST, SUPER_ADMIN):
        body = client(monkeypatch, viewer=viewer, people={"TRV-2": PEOPLE}).get("/v1/admin/bookings/TRV-2").json()
        assert body["customer"] == {"first_name": "Test", "last_name": "Customer", "phone": "+92 3001234567", "email": "ops@example.invalid"}
        passenger = body["passengers"][0]
        # Nothing is masked: the stored passport number, date of birth and expiry, in full.
        assert (passenger["document_number"], passenger["date_of_birth"], passenger["document_expiry"]) == ("AB1234567", "1990-01-31", "2027-01-15")
        assert passenger["document_validity"] == "expiring"  # 15 Jan 2027 is within 6 months of today (5 Nov 2026 in these tests)
        assert not [key for key in passenger if key.endswith("_masked")] and "can_reveal_identity" not in body and "•" not in str(body)
        assert [(e["action"], e["actor_role"], e["actor_name"]) for e in body["audit"]] == [("hold_created", "super_admin", "Sample Person")]
        assert "passengers" not in body["sections_not_available"] and "audit" not in body["sections_not_available"]
    other = client(monkeypatch, viewer=STAFF, people={"TRV-2": PEOPLE}).get("/v1/admin/bookings/TRV-1").json()
    assert "passengers" in other["sections_not_available"] and "customer" not in other


def test_list_shows_the_customer_when_there_is_no_agency(monkeypatch):
    rows = [booking(1, agency_id=None, agency_name=None, customer_name="Test Customer"), booking(2)]
    items = client(monkeypatch, rows=rows).get("/v1/admin/bookings").json()["items"]
    assert {i["booking_id"]: i["customer_or_agency"] for i in items} == {"TRV-1": "Test Customer", "TRV-2": "Karachi Travels"}


def test_the_reveal_endpoint_is_gone(monkeypatch):
    response = client(monkeypatch, viewer=SUPER_ADMIN).post("/v1/admin/bookings/TRV-2/travelers/0/reveal", json={"reason": "Ticketing needs it"})
    assert response.status_code in (404, 405)
    assert not hasattr(booking_people, "reveal")


PAYER = BackOfficeUser("u-6", "staff", NONE, frozenset({"record_payments"}))
PAYMENT_BODY = {"amount": {"amount_minor": 20_000, "currency": "PKR"}, "method": "jazzcash", "account_id": "acct-00000001",
                "reference": "JC-778", "received_at": "2026-11-05T06:30:00+00:00"}


@pytest.mark.parametrize("viewer,status", [(STAFF, 403), (STAFF_COST, 403), (PAYER, 201), (SUPER_ADMIN, 201)])
def test_recording_a_payment_needs_the_permission(monkeypatch, viewer, status):
    from app.db import booking_payments
    calls = []
    def record(reference, **kwargs):
        calls.append((reference, kwargs))
        return booking_payments.Payment("p1", kwargs["amount_minor"], "PKR", kwargs["method"], "JazzCash business wallet", kwargs["payer_reference"],
                                        kwargs["received_at"], viewer.user_id, viewer.role, NOW), "part_paid"
    monkeypatch.setattr(booking_payments, "record", record)
    response = client(monkeypatch, viewer=viewer).post("/v1/admin/bookings/TRV-2/payments", json=PAYMENT_BODY)
    assert response.status_code == status
    if status == 201:
        assert response.json()["payment_status"] == "part_paid" and response.json()["payment"]["method"] == "jazzcash"
        assert calls[0][0] == "TRV-2" and calls[0][1]["actor_user_id"] == viewer.user_id
    else:
        assert calls == []


@pytest.mark.parametrize("change,status", [
    ({"method": "cash"}, 422), ({"amount": {"amount_minor": 0, "currency": "PKR"}}, 422), ({"reference": ""}, 422),
    ({"received_at": "2026-11-05T06:30:00"}, 422), ({"received_at": "2026-11-06T06:30:00+00:00"}, 422),  # no zone; future
])
def test_payment_validation(monkeypatch, change, status):
    assert client(monkeypatch, viewer=PAYER).post("/v1/admin/bookings/TRV-2/payments", json={**PAYMENT_BODY, **change}).status_code == status


def test_detail_says_whether_the_viewer_may_record_payments(monkeypatch):
    assert client(monkeypatch, viewer=STAFF).get("/v1/admin/bookings/TRV-2").json()["can_record_payments"] is False
    assert client(monkeypatch, viewer=PAYER).get("/v1/admin/bookings/TRV-2").json()["can_record_payments"] is True


def test_part_paid_counts_as_unpaid_on_the_card_and_filters_as_part_paid(monkeypatch):
    rows = [booking(1, payment_status="part_paid", status="held", ticket_status="not_issued"), booking(2)]
    body = client(monkeypatch, rows=rows).get("/v1/admin/bookings").json()
    assert body["cards"]["unpaid"] == 1
    assert [i["statuses"]["payment"] for i in body["items"]] == ["part_paid", "paid"]
    filtered = client(monkeypatch, rows=rows).get("/v1/admin/bookings", params={"payment_status": "part_paid"}).json()
    assert [i["booking_id"] for i in filtered["items"]] == ["TRV-1"]


ISSUER = BackOfficeUser("u-7", "staff", NONE, frozenset({"issue_tickets"}))
ISSUER_COST = BackOfficeUser("u-8", "staff", FieldVisibility(supplier_names=False, cost_and_margin=True), frozenset({"issue_tickets"}))


def issuance_target(**overrides):
    from app.db import issuance as store
    values = dict(id="b1", reference="TRV-2", pnr="PNR2", provider="southair", product="flight", booking_status="held",
                  issuance_status="not_issued", hold_expires_at=NOW + timedelta(hours=5), currency="PKR", total_minor=1_000_000,
                  supplier_cost_minor=900_000, supplier_ref="REF", paid_minor=1_000_000, traveler_types=[(0, "ADT")])
    values.update(overrides)
    return store.Target(**values)


def checklist(monkeypatch, viewer, target, balance="50000.00", last=None):
    from unittest.mock import AsyncMock, MagicMock
    from app.core.config import settings
    from app.db import issuance as store
    monkeypatch.setattr(store, "load", lambda reference: target)
    monkeypatch.setattr(store, "last_attempt", lambda booking_id: last)
    supplier = MagicMock()
    supplier.profile = AsyncMock(return_value={"limit": {"cap": balance, "ccy": "PKR"}})
    monkeypatch.setattr(routes, "configured_client", lambda: supplier)
    monkeypatch.setattr(settings, "southair_ticketing_enabled", True)
    return client(monkeypatch, viewer=viewer).get("/v1/admin/bookings/TRV-2/issuance")


@pytest.mark.parametrize("viewer", [STAFF, STAFF_NAMES, ISSUER])
def test_checklist_has_no_supplier_fields_without_cost_permission(monkeypatch, viewer):
    response = checklist(monkeypatch, viewer, issuance_target())
    body = response.json()
    assert response.status_code == 200 and not ({"supplier_amount", "supplier_balance", "margin"} & set(body))
    assert "southair" not in response.text.lower() and "900000" not in response.text
    assert body["can_issue"] is (viewer is ISSUER) and body["full_payment_recorded"] is True and body["blockers"] == []


@pytest.mark.parametrize("viewer", [SUPER_ADMIN, ISSUER_COST])
def test_checklist_shows_supplier_amount_balance_and_margin_with_cost_permission(monkeypatch, viewer):
    body = checklist(monkeypatch, viewer, issuance_target()).json()
    assert body["supplier_amount"]["amount_minor"] == 900_000 and body["margin"]["amount_minor"] == 100_000
    assert body["supplier_balance"]["amount_minor"] == 5_000_000
    assert "southair" not in str(body).lower()


def test_checklist_blockers(monkeypatch):
    target = issuance_target(paid_minor=400_000, hold_expires_at=NOW + timedelta(seconds=30))
    body = checklist(monkeypatch, ISSUER, target).json()
    assert body["can_issue"] is False and body["can_request"] is False and body["amount_due"]["amount_minor"] == 600_000
    assert any("Full payment" in b for b in body["blockers"]) and any("expired" in b for b in body["blockers"])


@pytest.mark.parametrize("status, expires, reason", [
    ("expired", NOW - timedelta(hours=2), "The hold has expired."),            # the expiry job ran
    ("paid_not_ticketed", NOW - timedelta(hours=2), "The hold has expired."),  # money recorded, hold ran out
    ("held", NOW - timedelta(minutes=5), "The hold has expired or is about to expire."),  # time over, job not run yet
    ("held", NOW + timedelta(seconds=30), "The hold has expired or is about to expire."),
    ("pending_payment", NOW - timedelta(hours=1), "The hold has expired."),
    ("cancelled", NOW + timedelta(hours=5), "The booking isn't on hold."),
])
def test_one_hold_reason_only(status, expires, reason):
    """gateway#44: an expired booking said both "isn't on hold" and "has expired"."""
    from app.db import issuance as store
    reasons = store.blockers(issuance_target(booking_status=status, hold_expires_at=expires), NOW, 60)
    assert reasons == [reason]
    assert store.blockers(issuance_target(), NOW, 60) == []


@pytest.mark.parametrize("ticketing, confirm", [(False, False), (True, False)])
def test_checklist_gives_only_the_hold_reason_while_the_hold_is_gone(monkeypatch, ticketing, confirm):
    """gateway#44: an expired SooperFare booking showed the hold blocker and the ticketing switch notice together."""
    from app.core.config import settings
    monkeypatch.setattr(settings, "sooperfare_ticketing_enabled", ticketing)
    monkeypatch.setattr(settings, "sooperfare_confirm_enabled", confirm)
    expired = issuance_target(provider="sooperfare", booking_status="expired", hold_expires_at=NOW - timedelta(hours=2))
    body = checklist(monkeypatch, ISSUER, expired).json()
    assert body["blockers"] == ["The hold has expired."] and "ticketing_note" not in body
    assert body["ticketing_enabled"] is False and body["can_issue"] is False and body["can_request"] is False
    # While the hold is valid, the switch is the reason and its note shows.
    body = checklist(monkeypatch, ISSUER, issuance_target(provider="sooperfare")).json()
    assert body["blockers"] == [] and "SOOPERFARE_" in body["ticketing_note"] and body["can_issue"] is False


def test_checklist_for_an_expired_booking_with_ticketing_on_has_one_reason(monkeypatch):
    from app.core.config import settings
    monkeypatch.setattr(settings, "sooperfare_ticketing_enabled", True)
    monkeypatch.setattr(settings, "sooperfare_confirm_enabled", True)
    body = checklist(monkeypatch, ISSUER, issuance_target(provider="sooperfare", booking_status="expired",
                                                          hold_expires_at=NOW - timedelta(hours=2))).json()
    assert body["blockers"] == ["The hold has expired."] and "ticketing_note" not in body and body["ticketing_enabled"] is True


def test_checklist_shows_the_last_attempt_reason_and_check_with_supplier(monkeypatch):
    last = ("issuance_unknown", {"reason_code": "unclear_after_ticketing", "supplier_answer": "ok", "pnr_status": "OK"}, NOW)
    body = checklist(monkeypatch, ISSUER, issuance_target(issuance_status="unknown"), last=last).json()
    attempt = body["last_attempt"]
    assert attempt["outcome"] == "unknown" and attempt["pnr_status"] == "OK" and attempt["supplier_answer"] == "accepted the request"
    assert "didn't show a ticket number for every passenger" in attempt["reason"] and "Southair" not in attempt["reason"]
    assert body["can_check"] is True
    assert checklist(monkeypatch, STAFF, issuance_target(issuance_status="unknown"), last=last).json()["can_check"] is False  # no permission


def test_checklist_still_loads_when_the_last_attempt_cant_be_read(monkeypatch):
    from app.db import issuance as store
    body = checklist(monkeypatch, ISSUER, issuance_target()).json()
    assert "last_attempt" not in body and body["can_check"] is False
    monkeypatch.setattr(store, "last_attempt", lambda booking_id: (_ for _ in ()).throw(RuntimeError("db")))
    response = client(monkeypatch, viewer=ISSUER).get("/v1/admin/bookings/TRV-2/issuance")
    assert response.status_code == 200 and "last_attempt" not in response.json()


@pytest.mark.parametrize("path,body", [("/issue", None), ("/verify", None), ("/resolve", {"outcome": "not_issued", "reason": "Supplier said so"})])
def test_issue_verify_and_resolve_need_the_permission(monkeypatch, path, body):
    from app.services import issuance
    monkeypatch.setattr(issuance.store, "load", lambda reference: issuance_target(issuance_status="unknown"))
    monkeypatch.setattr(issuance.store, "claim", lambda *a: (_ for _ in ()).throw(AssertionError("must not claim")))
    response = client(monkeypatch, viewer=STAFF).post(f"/v1/admin/bookings/TRV-2/issuance{path}", json=body)
    assert response.status_code == 403 and "issue tickets permission" in response.json()["detail"]


def test_resolve_needs_a_reason_and_one_ticket_per_traveler(monkeypatch):
    api = client(monkeypatch, viewer=ISSUER)
    assert api.post("/v1/admin/bookings/TRV-2/issuance/resolve", json={"outcome": "not_issued", "reason": ""}).status_code == 422
    assert api.post("/v1/admin/bookings/TRV-2/issuance/resolve", json={"outcome": "issued", "reason": "Confirmed",
                    "ticket_numbers": [{"position": 0, "ticket_number": "2147483647001"}, {"position": 0, "ticket_number": "2147483647002"}]}).status_code == 422


def test_issue_result_carries_no_supplier_fields(monkeypatch):
    from app.services import issuance
    async def issue(reference, viewer, client_factory=None, accepted_cost_minor=None):
        return issuance.Outcome("issued", "issued", "Ticket issued.", {0: "2147483647001"})
    monkeypatch.setattr(issuance, "issue", issue)
    response = client(monkeypatch, viewer=ISSUER).post("/v1/admin/bookings/TRV-2/issuance/issue")
    assert response.json() == {"result": "issued", "issuance_status": "issued", "message": "Ticket issued.",
                               "tickets": [{"position": 0, "ticket_number": "2147483647001"}]}



def test_southair_holds_are_not_labelled_as_test_data():
    """Issue #79: Southair holds stored while Southair ran on its test host are ordinary bookings for staff."""
    from app.services.admin_bookings import data_label, is_sample
    held, imported = booking(1, import_source="southair_uat"), booking(2, import_source="legacy_test_csv")
    assert (is_sample(held), data_label(held)) == (False, None)
    assert (is_sample(imported), data_label(imported)) == (True, "Imported")


def test_resend_email_route(monkeypatch):
    """gateway#53: admin Resend email; back office only; refusals keep their status and message."""
    from app.services import customer_emails
    calls = []

    def resend(reference, kind, actor):
        calls.append((reference, kind, actor))
        if kind == "ticket_issued":
            raise customer_emails.ResendRefused(409, "This email was never sent for this booking, so there is nothing to resend.")
        return False, "Email blocked: AWS hasn't approved Travelian's email account for all addresses yet."

    monkeypatch.setattr(customer_emails, "resend", resend)
    reference = ROWS[1].booking_id
    response = client(monkeypatch).post(f"/v1/admin/bookings/{reference}/emails/booking_held/resend")
    assert response.status_code == 200 and response.json() == {"sent": False, "message": "Email blocked: AWS hasn't approved Travelian's email account for all addresses yet."}
    assert calls[-1] == (reference, "booking_held", SUPER_ADMIN.user_id)
    refused = client(monkeypatch).post(f"/v1/admin/bookings/{reference}/emails/ticket_issued/resend")
    assert refused.status_code == 409 and "never sent" in refused.json()["detail"]
    assert client(monkeypatch).post("/v1/admin/bookings/TRV-NOPE/emails/booking_held/resend").status_code == 404
    assert client(monkeypatch, viewer=None).post(f"/v1/admin/bookings/{reference}/emails/booking_held/resend").status_code == 403


def test_change_customer_email_route(monkeypatch):
    """gateway#59: staff fix the customer's email after a bounce; refusals keep their status."""
    from app.services import customer_emails
    calls = []

    def change(reference, email, actor):
        calls.append((reference, email, actor))
        if email == "bad":
            raise customer_emails.ResendRefused(422, "Enter a valid email address, e.g. name@example.com.")
        return email

    monkeypatch.setattr(customer_emails, "change_address", change)
    reference = ROWS[1].booking_id
    ok = client(monkeypatch).put(f"/v1/admin/bookings/{reference}/customer-email", json={"email": "ali.new@example.invalid"})
    assert ok.status_code == 200 and ok.json()["email"] == "ali.new@example.invalid" and calls[-1][2] == SUPER_ADMIN.user_id
    assert client(monkeypatch).put(f"/v1/admin/bookings/{reference}/customer-email", json={"email": "bad"}).status_code == 422
    assert client(monkeypatch).put("/v1/admin/bookings/TRV-NOPE/customer-email", json={"email": "a@b.co"}).status_code == 404
    assert client(monkeypatch, viewer=None).put(f"/v1/admin/bookings/{reference}/customer-email", json={"email": "a@b.co"}).status_code == 403


def test_lists_carry_the_airline_for_the_logo():
    """#75: the Bookings list, a person's bookings and notifications show the airline logo."""
    from app.services.admin_bookings import airline_of
    legs = [{"airline_code": "pa", "airline_name": "Airblue", "flight_number": "PA401"},
            {"airline_code": "PA", "airline_name": "Airblue", "flight_number": "PA402"}]
    assert airline_of(legs) == {"airline_code": "PA", "airline_name": "Airblue", "flight_number": "PA401 / PA402"}
    assert airline_of([{"carrier": "Z8", "flight_number": "Z8266"}]) == {"airline_code": "Z8", "flight_number": "Z8266"}
    assert airline_of(None) == {} and airline_of([]) == {} and airline_of(["junk"]) == {}


def test_bookings_list_items_have_the_airline(monkeypatch):
    rows = [booking(1, itinerary=[{"origin": "LHE", "destination": "KHI", "airline_code": "PA", "airline_name": "Airblue", "flight_number": "PA401"}]),
            booking(2)]
    items = client(monkeypatch, rows=rows).get("/v1/admin/bookings").json()["items"]
    by_id = {item["booking_id"]: item for item in items}
    assert (by_id["TRV-1"]["airline_code"], by_id["TRV-1"]["airline_name"], by_id["TRV-1"]["flight_number"]) == ("PA", "Airblue", "PA401")
    assert "airline_code" not in by_id["TRV-2"]


def test_change_customer_contact_route(monkeypatch):
    """travelian#56: staff change the customer's mobile and email in place (no re-hold); refusals keep their status."""
    from app.services import booking_contact
    calls = []

    def change(reference, *, email, phone_code, phone, actor_user_id, website):
        calls.append((reference, email, phone_code, phone, actor_user_id, website))
        booking_contact.clean(email, phone_code, phone)
        return booking_contact.Changed(contact=booking_contact.Contact(email=email or "ali@example.invalid", phone_code=phone_code, phone=phone))

    monkeypatch.setattr(booking_contact, "change", change)
    reference = ROWS[1].booking_id
    url = f"/v1/admin/bookings/{reference}/customer-contact"
    ok = client(monkeypatch).put(url, json={"phone_code": "+92", "phone": "3001234567", "email": "ali.new@example.invalid"})
    assert ok.status_code == 200 and ok.json() == {"phone": "+92 3001234567", "email": "ali.new@example.invalid", "message": "Contact details saved."}
    assert calls[-1] == (reference, "ali.new@example.invalid", "+92", "3001234567", SUPER_ADMIN.user_id, False)
    assert client(monkeypatch).put(url, json={"phone_code": "+92", "phone": "12"}).status_code == 422
    assert client(monkeypatch).put(url, json={"phone_code": "92", "phone": "3001234567"}).status_code == 422
    assert client(monkeypatch).put(url, json={"phone_code": "+92", "phone": "3001234567", "email": "bad"}).status_code == 422
    assert client(monkeypatch).put("/v1/admin/bookings/TRV-NOPE/customer-contact", json={"phone_code": "+92", "phone": "3001234567"}).status_code == 404
    assert client(monkeypatch, viewer=None).put(url, json={"phone_code": "+92", "phone": "3001234567"}).status_code == 403


def test_unknown_issuance_card_lists_flights_with_an_unknown_issuing_outcome(monkeypatch):
    """gateway#85: the Unknown issuance card and its list on Bookings > Flights; the dashboard opens it with the same count."""
    rows = [*ROWS, booking(10, status="confirmed", ticket_status="unknown"), booking(11, status="held", ticket_status="unknown",
                                                                                     hold_expires_at=NOW - timedelta(days=1))]
    api = client(monkeypatch, rows)
    flights = api.get("/v1/admin/bookings", params={"product": "flight"}).json()["cards"]
    assert flights["unknown_issuance"] == 2
    picked = api.get("/v1/admin/bookings", params={"product": "flight", "card": "unknown_issuance"}).json()
    assert sorted(i["booking_id"] for i in picked["items"]) == ["TRV-10", "TRV-11"]
    assert api.get("/v1/admin/dashboard/summary").json()["needs_action"]["unknown_issuance"] == 2
