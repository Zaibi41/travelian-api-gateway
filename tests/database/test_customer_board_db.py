"""Customer board (migration 0075, travelian#474): scope, links, validation and the follow-up reminder. Synthetic data only."""

import asyncio
from datetime import date, datetime, timezone

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import text

from app.api.routes import customer_board as routes
from app.core.agency_user import AgencyViewer, require_booking_user
from app.core.config import settings
from app.core.field_visibility import ALL, NONE, BackOfficeUser
from app.core.modules import module_for_path
from app.services import follow_up_reminders, notifications

ADMIN = BackOfficeUser("u-admin", "super_admin", ALL, frozenset())
OWNER = AgencyViewer(user_id="u-one", role="agency_owner", visibility=NONE, actions=frozenset(), agency_id="ag-1")
OTHER = AgencyViewer(user_id="u-two", role="agency_owner", visibility=NONE, actions=frozenset(), agency_id="ag-2")


@pytest.fixture
def db(database):
    connection, metadata, _ = database
    for user in ("u-admin", "u-one", "u-two"):
        connection.execute(metadata.tables["users"].insert().values(id=user, cognito_issuer="https://t.invalid", cognito_sub=user,
                                                                    email=f"{user}@example.invalid"))
    connection.execute(text("INSERT INTO agencies (id, name, status) VALUES ('ag-1', 'Synthetic One', 'active'), ('ag-2', 'Synthetic Two', 'active')"))
    for agency, user in (("ag-1", "u-one"), ("ag-2", "u-two")):
        connection.execute(text("INSERT INTO agency_cognito_assignments (agency_id, issuer, subject, user_id)"
                                " VALUES (:a, 'https://t.invalid', :u, :u)"), {"a": agency, "u": user})
    return connection


def api(viewer):
    app = FastAPI()
    app.include_router(routes.router, prefix="/v1")
    app.dependency_overrides[require_booking_user] = lambda: viewer
    return TestClient(app)


def test_board_is_scoped_to_its_owner(db):
    made = api(OWNER).post("/v1/customer-board", json={"customer_name": " Test Customer ", "phone": "0300 1234567", "email": "",
                                                       "follow_up_on": "2026-12-30"})
    assert made.status_code == 201
    card = made.json()
    assert card["customer_name"] == "Test Customer" and card["stage"] == "enquiry" and "email" not in card
    assert [c["id"] for c in api(OWNER).get("/v1/customer-board").json()["cards"]] == [card["id"]]
    for stranger in (OTHER, ADMIN):
        assert api(stranger).get("/v1/customer-board").json()["cards"] == []
        assert api(stranger).patch(f"/v1/customer-board/{card['id']}", json={"stage": "won"}).status_code == 404
        assert api(stranger).delete(f"/v1/customer-board/{card['id']}").status_code == 404
    moved = api(OWNER).patch(f"/v1/customer-board/{card['id']}", json={"stage": "quoted", "follow_up_on": None}).json()
    assert moved["stage"] == "quoted" and "follow_up_on" not in moved and moved["phone"] == "0300 1234567"
    assert api(OWNER).delete(f"/v1/customer-board/{card['id']}").status_code == 204


def test_bad_values_and_links_are_refused(db):
    client = api(OWNER)
    assert client.post("/v1/customer-board", json={"customer_name": "  "}).status_code == 422
    assert client.post("/v1/customer-board", json={"customer_name": "T", "stage": "maybe"}).status_code == 422
    missing = "00000000-0000-4000-8000-000000000000"
    assert client.post("/v1/customer-board", json={"customer_name": "T", "quotation_id": missing}).status_code == 422
    assert client.post("/v1/customer-board", json={"customer_name": "T", "person_id": missing}).status_code == 422


def test_follow_up_reminder_is_sent_once_per_date(db, monkeypatch):
    sent = []
    monkeypatch.setattr(notifications, "email_on", lambda: True)
    monkeypatch.setattr(notifications, "_send_to_one", lambda to, subject, body: sent.append((to, subject, body)) or True)
    client = api(OWNER)
    card = client.post("/v1/customer-board", json={"customer_name": "Due Customer", "phone": "03001234567", "follow_up_on": "2026-12-28"}).json()
    client.post("/v1/customer-board", json={"customer_name": "Later", "follow_up_on": "2026-12-29"})
    client.post("/v1/customer-board", json={"customer_name": "Closed", "stage": "won", "follow_up_on": "2026-12-01"})
    early = datetime(2026, 12, 28, 8, 0, tzinfo=timezone.utc)
    now = datetime(2026, 12, 28, 10, 0, tzinfo=timezone.utc)
    assert asyncio.run(follow_up_reminders.run_once(early)) == "Waiting for 09:00" and not sent
    assert asyncio.run(follow_up_reminders.run_once(now)) == "1 sent"
    assert sent[0][:2] == ("u-one@example.invalid", "Follow up: Due Customer") and "0300" not in sent[0][2]
    assert asyncio.run(follow_up_reminders.run_once(now)) == "0 sent"
    client.patch(f"/v1/customer-board/{card['id']}", json={"follow_up_on": "2026-12-27"})
    assert asyncio.run(follow_up_reminders.run_once(now)) == "1 sent"


def test_nothing_is_marked_while_email_is_off(db, monkeypatch):
    monkeypatch.setattr(notifications, "email_on", lambda: False)
    api(OWNER).post("/v1/customer-board", json={"customer_name": "Due", "follow_up_on": date(2026, 12, 1).isoformat()})
    assert asyncio.run(follow_up_reminders.run_once()) == "Email is off"
    assert db.execute(text("SELECT count(*) FROM customer_board_cards WHERE reminded_for IS NOT NULL")).scalar() == 0


def test_the_board_is_part_of_the_customers_module():
    assert module_for_path(f"{settings.api_prefix}/customer-board") == "customers"


def test_time_limit_reminder_is_sent_the_chosen_hours_before_once_per_limit(db, monkeypatch):
    sent, works = [], [False, True, True]
    monkeypatch.setattr(notifications, "email_on", lambda: True)
    monkeypatch.setattr(notifications, "_send_to_one", lambda to, subject, body: sent.append((to, subject, body)) or works.pop(0))
    client = api(OWNER)
    made = client.post("/v1/customer-board", json={"customer_name": "Held Customer", "phone": "03001234567", "pnr": "abc123",
                                                   "ticket_by": "2099-01-10T18:00:00+05:00", "ticket_remind_hours": 3})
    assert made.status_code == 201
    card = made.json()
    assert card["pnr"] == "ABC123" and card["ticket_remind_hours"] == 3
    # 3 hours before 18:00 PKT is 10:00 UTC
    before = datetime(2099, 1, 10, 9, 59, tzinfo=timezone.utc)
    due = datetime(2099, 1, 10, 10, 0, tzinfo=timezone.utc)
    assert asyncio.run(follow_up_reminders.run_once(before)) == "0 sent" and not sent
    assert asyncio.run(follow_up_reminders.run_once(due)) == "0 sent, 0 time limit sent, 1 time limit not sent"
    assert asyncio.run(follow_up_reminders.run_once(due)) == "0 sent, 1 time limit sent"
    assert sent[-1][:2] == ("u-one@example.invalid", "Ticketing time limit: Held Customer")
    assert "ABC123" in sent[-1][2] and "10 Jan 2099, 18:00 Pakistan time" in sent[-1][2] and "0300" not in sent[-1][2]
    assert asyncio.run(follow_up_reminders.run_once(due)) == "0 sent"
    client.patch(f"/v1/customer-board/{card['id']}", json={"ticket_by": "2099-01-10T19:00:00+05:00"})
    assert asyncio.run(follow_up_reminders.run_once(datetime(2099, 1, 10, 11, 0, tzinfo=timezone.utc))) == "0 sent, 1 time limit sent"
    cleared = client.patch(f"/v1/customer-board/{card['id']}", json={"ticket_by": None}).json()
    assert "ticket_by" not in cleared and "ticket_remind_hours" not in cleared


def test_a_passed_time_limit_is_refused_and_a_closed_card_is_not_reminded(db, monkeypatch):
    sent = []
    monkeypatch.setattr(notifications, "email_on", lambda: True)
    monkeypatch.setattr(notifications, "_send_to_one", lambda *args: sent.append(args) or True)
    client = api(OWNER)
    assert client.post("/v1/customer-board", json={"customer_name": "T", "ticket_by": "2020-01-01T10:00:00+05:00"}).status_code == 422
    assert client.post("/v1/customer-board", json={"customer_name": "T", "ticket_by": "2099-01-01T10:00:00"}).status_code == 422
    client.post("/v1/customer-board", json={"customer_name": "Won", "stage": "won", "ticket_by": "2099-01-10T18:00:00+05:00"})
    client.post("/v1/customer-board", json={"customer_name": "Gone", "ticket_by": "2099-01-09T18:00:00+05:00"})
    # nothing after the limit has passed, and nothing for a closed card
    assert asyncio.run(follow_up_reminders.run_once(datetime(2099, 1, 10, 9, 0, tzinfo=timezone.utc))) == "0 sent" and not sent
