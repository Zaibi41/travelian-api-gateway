"""gateway#96: Bookings > Group Ticketing columns, actions and the Awaiting issuance / Payment pending cards."""

from datetime import timedelta

import pytest

from app.services import group_holds
from tests.core.test_admin_bookings import NOW, STAFF, SUPER_ADMIN, booking, client

LEG = {"origin": "LHE", "destination": "JED", "departure_local": "2026-12-01T14:30:00", "airline_name": "Airblue"}


def group(n, **overrides):
    values = dict(product="group", provider="skypass", status="held", payment_status="unpaid", ticket_status="not_issued",
                  hold_expires_at=NOW + timedelta(hours=5), itinerary=[LEG], seats=3)
    return booking(n, **{**values, **overrides})


ROWS = [
    group(1),                                                                          # payment pending
    group(2, payment_status="paid"),                                                   # paid hold
    group(3, payment_status="paid", hold_expires_at=NOW - timedelta(hours=1)),         # paid past the hold time (gateway#109)
    group(4, status="confirmed", payment_status="paid", final_pnr="ABC123", hold_expires_at=None),
    group(5, status="ticket_issued", payment_status="paid", ticket_status="issued"),
    group(6, status="paid_not_ticketed", payment_status="part_paid", ticket_status="requested"),
    group(7, status="cancelled"),
    group(8, status="requested", payment_status="unpaid", hold_expires_at=None),
    group(9, payment_status="paid", ticket_status="unknown"),
]


@pytest.fixture(autouse=True)
def providers(monkeypatch):
    monkeypatch.setattr(group_holds, "provider_for", lambda vendor: object() if vendor else None)
    monkeypatch.setattr(group_holds, "_now", lambda: NOW)


def listed(api, **params):
    return api.get("/v1/admin/bookings", params={"product": "group", **params}).json()


def test_awaiting_issuance_and_payment_pending_for_group(monkeypatch):
    api = client(monkeypatch, rows=ROWS)
    cards = listed(api)["cards"]
    assert (cards["awaiting_issuance"], cards["payment_pending"]) == (3, 1)
    assert sorted(i["booking_id"] for i in listed(api, card="awaiting_issuance")["items"]) == ["TRV-2", "TRV-3", "TRV-4"]
    assert [i["booking_id"] for i in listed(api, card="payment_pending")["items"]] == ["TRV-1"]
    needs = api.get("/v1/admin/dashboard/summary", params={"product": "group"}).json()["needs_action"]
    assert (needs["pending_issuance"], needs["payment_pending"]) == (3, 1)
    queue = api.get("/v1/admin/attention-queue", params={"product": "group", "limit": 20}).json()["items"]
    due = {item["booking_id"]: item.get("due_at") for item in queue}
    assert set(due) == {"TRV-1", "TRV-2", "TRV-3", "TRV-4"} and due["TRV-3"] is None and due["TRV-2"] is not None


def test_group_columns_and_actions(monkeypatch):
    items = {i["booking_id"]: i for i in listed(client(monkeypatch, rows=ROWS))["items"]}
    assert (items["TRV-1"]["departure_local"], items["TRV-1"]["seats"]) == (LEG["departure_local"], 3)
    assert {k for k, i in items.items() if i["can_release"]} == {"TRV-1", "TRV-2"}
    assert {k for k, i in items.items() if i["can_confirm"]} == {"TRV-2", "TRV-3"}


def test_no_release_without_a_release_call(monkeypatch):
    rows = [group(1, provider="dhillu_sahi"), group(2, provider=None)]
    assert [i["can_release"] for i in listed(client(monkeypatch, rows=rows))["items"]] == [False, False]


def test_staff_without_permissions_get_no_supplier_data_and_no_confirm(monkeypatch):
    body = listed(client(monkeypatch, rows=ROWS, viewer=STAFF))
    assert "providers" not in body["filter_options"]
    for item in body["items"]:
        assert not {"provider", "pnr", "supplier_cost", "margin"} & set(item)
        assert item["can_confirm"] is False


def test_other_products_get_no_group_fields(monkeypatch):
    api = client(monkeypatch, viewer=SUPER_ADMIN)
    for item in api.get("/v1/admin/bookings").json()["items"]:
        assert not {"departure_local", "seats", "can_release", "can_confirm"} & set(item)
