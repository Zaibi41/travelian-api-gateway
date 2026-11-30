"""System > Settings, Logs > Errors, Jobs and Audit on the real app (migration 0047)."""

import asyncio
import json
import logging
from datetime import datetime, timedelta, timezone
from unittest.mock import AsyncMock
from zoneinfo import ZoneInfo

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import text

from app.core.authentication import AuthenticatedUser, require_authenticated_user
from app.core.config import settings
from app.db import finance, system_settings as store
from app.db.users import ensure_user
from app.main import app
from app.services import customer_emails, error_log, jobs, journey_reminders, notification_settings, notifications

pytestmark = pytest.mark.module_access
URL = "/v1/admin/system"
SETTINGS = {"emails": ["ops@travelian.pk", "admin@travelian.pk"], "email_enabled": True, "reminder_enabled": True, "reminder_hours": 24, "reminder_text": ""}
PKT = ZoneInfo("Asia/Karachi")


def sign_in(connection, role_id):
    identity = AuthenticatedUser(issuer="https://test.invalid", subject=f"sys-{role_id}", client_id="testclient")
    profile = ensure_user(connection, identity)
    connection.execute(text("UPDATE users SET role_id=:r, display_name='Muhammad Azam' WHERE id=:id"), {"r": role_id, "id": profile.id})
    app.dependency_overrides[require_authenticated_user] = lambda: identity
    return profile.id


@pytest.fixture
def admin(database, monkeypatch):
    connection, _, _ = database
    user_id = sign_in(connection, 3)
    monkeypatch.setattr(settings, "notify_email_enabled", True)
    monkeypatch.setattr(settings, "notify_emails", "server@travelian.pk")
    notification_settings.forget()
    jobs._written.clear()
    try:
        yield TestClient(app), connection, user_id
    finally:
        app.dependency_overrides.pop(require_authenticated_user, None)
        notification_settings.forget()


def test_settings_start_with_the_servers_own_then_are_saved_and_audited(admin):
    http, connection, user_id = admin
    first = http.get(URL + "/notifications").json()
    assert first["emails"] == ["server@travelian.pk"] and first["reminder_enabled"] is False and first["updated_at"] is None
    assert "[Passenger Name]" in first["reminder_text"]
    saved = http.put(URL + "/notifications", json={**SETTINGS, "emails": [" ops@travelian.pk ", "admin@travelian.pk", "OPS@travelian.pk", ""]}).json()
    assert saved["emails"] == SETTINGS["emails"] and notifications.recipients() == SETTINGS["emails"]
    http.put(URL + "/notifications", json=SETTINGS)  # nothing changed: nothing more is logged
    rows = connection.execute(text("SELECT actor_user_id, after FROM finance_audit_log WHERE action='notification_settings_saved'")).all()
    assert len(rows) == 1 and rows[0][0] == user_id and rows[0][1]["reminder_enabled"] is True


@pytest.mark.parametrize("change", [{"emails": ["not-an-email"]}, {"emails": []}, {"reminder_hours": 0}, {"reminder_hours": 169}, {"emails": ["a@b.pk\nBcc: x@y.pk"]}])
def test_settings_refuse_bad_values(admin, change):
    http, connection, _ = admin
    assert http.put(URL + "/notifications", json={**SETTINGS, **change}).status_code == 422
    assert store.notification_settings() is None


def test_email_can_be_turned_off_here_but_never_on_without_the_server(admin, monkeypatch):
    http, _, _ = admin
    http.put(URL + "/notifications", json={**SETTINGS, "email_enabled": False})
    assert notifications.email_configured() is False
    http.put(URL + "/notifications", json=SETTINGS)
    assert notifications.email_configured() is True
    monkeypatch.setattr(settings, "notify_email_enabled", False)
    assert notifications.email_configured() is False
    assert http.get(URL + "/notifications").json()["email_ready"] is False


def test_send_test_goes_to_the_saved_addresses_and_says_what_failed(admin, monkeypatch):
    http, connection, _ = admin
    sent = []
    monkeypatch.setattr(customer_emails, "ses_send", lambda to, email: sent.append(to) or ((True, "sent") if to.startswith("ops") else (False, "refused by SES")))
    http.put(URL + "/notifications", json=SETTINGS)
    answer = http.post(URL + "/notifications/test-email").json()
    assert sent == SETTINGS["emails"] and answer == {"sent": False, "message": "1 of 2 not sent: refused by SES"}
    assert connection.scalar(text("SELECT count(*) FROM finance_audit_log WHERE action='test_email_sent'")) == 1


@pytest.mark.parametrize("role", [1, 2, 4, 5, 6])
def test_super_admin_only(admin, role):
    http, connection, _ = admin
    sign_in(connection, role)
    for method, path in (("get", "/notifications"), ("put", "/notifications"), ("post", "/notifications/test-email"), ("get", "/errors"),
                         ("get", "/jobs"), ("post", "/jobs/hold_expiry/run")):
        assert http.request(method, URL + path, json=SETTINGS if method == "put" else None).status_code == 403, path


# ---------- jobs ----------

def test_jobs_list_and_run_now_records_failure_and_success(admin, monkeypatch):
    http, connection, _ = admin
    listed = http.get(URL + "/jobs").json()
    assert [j["id"] for j in listed["jobs"]] == list(jobs.JOBS) and listed["failed"] == 0 and listed["jobs"][0]["last_run_at"] is None

    async def fails():
        raise RuntimeError("postgres://user:secret@host")

    monkeypatch.setitem(jobs.JOBS, "supplier_balances", jobs.Job("supplier_balances", "Supplier balance check", lambda: 60, fails))
    answer = http.post(URL + "/jobs/supplier_balances/run")
    job = answer.json()["jobs"][0]
    assert job["ok"] is False and job["message"] == "Failed (RuntimeError)" and answer.json()["failed"] == 1 and "secret" not in answer.text
    monkeypatch.setitem(jobs.JOBS, "supplier_balances", jobs.Job("supplier_balances", "Supplier balance check", lambda: 60, AsyncMock(return_value=None)))
    job = http.post(URL + "/jobs/supplier_balances/run").json()["jobs"][0]
    assert job["ok"] is True and job["next_run_at"] > job["last_run_at"]
    assert http.post(URL + "/jobs/nothing/run").status_code == 404
    assert connection.scalar(text("SELECT count(*) FROM finance_audit_log WHERE action='job_run_now'")) == 2


# ---------- errors ----------

def record(name, message, level=logging.WARNING, args=(), **extra):
    r = logging.LogRecord(name, level, __file__, 10, message, args, None)
    r.__dict__.update(extra)
    return r


def test_error_rows_keep_only_named_technical_fields():
    row = error_log.row_of(record("app.vendors.flights.southair.client", "Southair login failed", error_code="login_failed", password="p4ss", passenger="Ali Khan",
                                  reference="TRV-ABC123"))
    assert row["area"] == "supplier" and row["reference"] == "TRV-ABC123" and "login_failed" in row["detail"]
    assert "p4ss" not in str(row) and "Ali" not in str(row)
    assert error_log.row_of(record("app.vendors.payments.payfast", "x"))["area"] == "payment"
    assert "secret-value" not in str(error_log.row_of(record("app.services.live_flights", "Failed: %s", args=("secret-value",))))
    assert error_log.row_of(record("app.services.live_flights", "x", level=logging.INFO)) is None
    assert error_log.row_of(record("app.core.config", "x")) is None


def test_errors_are_listed_filtered_and_old_ones_removed(admin):
    http, connection, _ = admin
    now = datetime.now(timezone.utc)
    rows = [{"at": now - timedelta(days=age), "area": area, "message": f"{area} {age}", "reference": None, "detail": None}
            for area, age in (("search", 0), ("supplier", 1), ("payment", 91))]
    store.record_errors(rows)
    body = http.get(URL + "/errors").json()
    assert [i["message"] for i in body["items"]] == ["search 0", "supplier 1"] and body["total"] == 2
    assert [i["area"] for i in http.get(URL + "/errors", params={"area": "supplier"}).json()["items"]] == ["supplier"]
    assert http.get(URL + "/errors", params={"area": "other"}).status_code == 422
    today = now.astimezone(PKT).date().isoformat()
    assert http.get(URL + "/errors", params={"date_from": today}).json()["total"] == 1


# ---------- reminders ----------

def leg(origin, destination, leaves, lands, number="PK301"):
    return {"origin": origin, "destination": destination, "departure_local": leaves, "arrival_local": lands, "flight_number": number}


def test_due_legs_are_the_first_flight_of_each_journey_inside_the_lead_time():
    now = datetime(2026, 12, 1, 9, 0, tzinfo=PKT)
    out = [leg("LHE", "DXB", "2026-12-02T08:00:00", "2026-12-02T10:30:00"), leg("DXB", "LHR", "2026-12-02T13:00:00", "2026-12-02T18:00:00")]
    back = leg("LHR", "LHE", "2026-12-20T08:00:00", "2026-12-20T20:00:00")
    assert [x["origin"] for x in journey_reminders.due_legs([*out, back], now, 24)] == ["LHE"]  # not the connection, not the return
    assert journey_reminders.due_legs(out, now, 12) == []
    assert journey_reminders.due_legs(out, datetime(2026, 12, 2, 8, 1, tzinfo=PKT), 24) == []  # already left
    assert journey_reminders.due_legs([{"origin": "LHE"}, None], now, 24) == []


def test_message_fills_the_placeholders():
    text_ = journey_reminders.message("[Passenger Name] [Flight No.] [Origin]-[Destination] [Date/Time]", ["Mr Ali Khan"], leg("LHE", "DXB", "2026-12-02T08:00:00", ""))
    assert text_ == "Mr Ali Khan PK301 LHE-DXB 02 Dec 2026, 08:00"


def booking(connection, itinerary, status="ticket_issued", is_test=False, email="ali@example.com"):
    from uuid import uuid4

    booking_id = str(uuid4())
    reference = "TRV-" + booking_id[:8].upper()
    connection.execute(text(
        "INSERT INTO bookings (id, reference, product, booking_status, payment_status, issuance_status, currency, total_minor, supplier_cost_minor,"
        " itinerary, is_test, pnr) VALUES (:id, :ref, 'flight', :s, 'paid', 'issued', 'PKR', 100, 100, CAST(:it AS jsonb), :test, 'ABC123')"),
        {"id": booking_id, "ref": reference, "s": status, "it": json.dumps(itinerary), "test": is_test})
    connection.execute(text("INSERT INTO booking_customers (booking_id, first_name, last_name, phone_code, phone, email) VALUES (:b, 'Ali', 'Khan', '92', '3001234567', :e)"),
                       {"b": booking_id, "e": email})
    return reference


def test_reminders_go_once_to_ticketed_bookings_only(admin, monkeypatch):
    http, connection, _ = admin
    sent = []
    monkeypatch.setattr(customer_emails, "ses_send", lambda to, email: sent.append((to, email.text)) or (True, "sent"))
    now = datetime.now(PKT).replace(microsecond=0)
    leaves = (now + timedelta(hours=10)).strftime("%Y-%m-%dT%H:%M:00")
    flights = [leg("LHE", "DXB", leaves, leaves)]
    booking(connection, flights)
    booking(connection, flights, status="held")
    booking(connection, flights, is_test=True)
    assert asyncio.run(journey_reminders.run_once(now)) == "Reminders are off" and sent == []
    http.put(URL + "/notifications", json={**SETTINGS, "reminder_hours": 5})
    assert asyncio.run(journey_reminders.run_once(now)) == "0 sent"
    http.put(URL + "/notifications", json=SETTINGS)
    assert asyncio.run(journey_reminders.run_once(now)) == "1 sent"
    assert asyncio.run(journey_reminders.run_once(now)) == "0 sent" and len(sent) == 1
    assert sent[0][0] == "ali@example.com" and "PK301" in sent[0][1]
    events = connection.execute(text("SELECT details FROM booking_events WHERE action='journey_reminder_sent'")).all()
    assert len(events) == 1 and events[0][0]["to"] == "a***@example.com"


def test_a_failed_reminder_is_recorded_and_not_repeated(admin, monkeypatch):
    http, connection, _ = admin
    monkeypatch.setattr(customer_emails, "ses_send", lambda to, email: (False, "refused"))
    now = datetime.now(PKT).replace(microsecond=0)
    leaves = (now + timedelta(hours=10)).strftime("%Y-%m-%dT%H:%M:00")
    booking(connection, [leg("LHE", "DXB", leaves, leaves)])
    http.put(URL + "/notifications", json=SETTINGS)
    assert asyncio.run(journey_reminders.run_once(now)) == "0 sent, 1 not sent"
    assert asyncio.run(journey_reminders.run_once(now)) == "0 sent"
    assert connection.scalar(text("SELECT ok FROM journey_reminders")) is False


# ---------- audit ----------

def test_audit_shows_names_kinds_people_and_bookings(admin):
    http, connection, user_id = admin
    reference = booking(connection, [])
    booking_id = connection.scalar(text("SELECT id FROM bookings WHERE reference=:r"), {"r": reference})
    finance.audit(connection, finance.Actor(user_id, "super_admin"), "supplier_payment_settled", "booking", booking_id, after={"by_user_id": user_id, "note": "x"})
    finance.audit(connection, finance.Actor(user_id, "super_admin"), "payment_shortfall_accepted", "booking", reference)
    finance.audit(connection, finance.Actor(user_id, "super_admin"), "user_disabled", "user", user_id, reason="Left")
    finance.audit(connection, finance.SYSTEM, "supplier_balance_checked", "supplier_wallet", "southair")
    url = "/v1/admin/finance/audit-log"
    body = http.get(url).json()
    by_action = {e["action"]: e for e in body["entries"]}
    assert by_action["supplier_payment_settled"]["booking_reference"] == reference
    assert by_action["payment_shortfall_accepted"]["booking_reference"] == reference
    assert by_action["user_disabled"]["actor_name"] == by_action["user_disabled"]["subject"] == "Muhammad Azam"
    assert body["names"] == {user_id: "Muhammad Azam"} and body["people"] == [{"id": user_id, "name": "Muhammad Azam"}]
    assert body["total"] == 4
    assert http.get(url, params={"kind": "people"}).json()["total"] == 3
    assert [e["action"] for e in http.get(url, params={"kind": "automatic"}).json()["entries"]] == ["supplier_balance_checked"]
    assert http.get(url, params={"who": "nobody"}).json()["total"] == 0
    assert http.get(url, params={"booking_reference": reference}).json()["total"] == 2


def test_audit_describes_a_ticket_sale(admin):
    http, connection, user_id = admin
    from tests.database.test_finance_ops_db import sale
    from app.db import finance_ops as ops

    entry = ops.create_sale(finance.Actor(user_id, "super_admin"), sale(cost_minor=7_000_000, sale_minor=7_500_000), finance_role=True)
    ops.delete_sale(finance.Actor(user_id, "super_admin"), entry.id, "Entered twice")
    row = http.get("/v1/admin/finance/audit-log", params={"action": "ticket_sale_voided"}).json()["entries"][0]
    assert row["subject"] == f"#{entry.number} – {entry.passenger_name} – Rs 75,000" and row["reason"] == "Entered twice"
    assert row["subject_supplier"]


# ---------- announcements ----------

def test_announcement_audience_edit_and_who_sees_it(admin):
    http, connection, _ = admin
    url = "/v1/admin/announcements"
    for audience in ("staff", "agencies", "both"):
        assert http.post(url, json={"message": f"For {audience}", "audience": audience}).json()["audience"] == audience
    seen = lambda: {i["message"] for i in http.get(url).json()["items"]}  # noqa: E731
    assert seen() == {"For staff", "For both"}
    target = next(i for i in http.get(url + "/all").json()["items"] if i["audience"] == "agencies")
    sign_in(connection, 2)
    assert seen() == {"For agencies", "For both"}
    assert http.put(f"{url}/{target['id']}", json={"message": "Hacked"}).status_code == 403
    sign_in(connection, 6)
    assert seen() == {"For agencies", "For both"}
    sign_in(connection, 1)
    assert http.get(url).status_code == 403
    sign_in(connection, 3)
    edited = http.put(f"{url}/{target['id']}", json={"message": "For all of you", "audience": "both"}).json()
    assert (edited["message"], edited["audience"]) == ("For all of you", "both") and "For all of you" in seen()
    http.post(f"{url}/{target['id']}/end")
    assert http.put(f"{url}/{target['id']}", json={"message": "Again"}).status_code == 409
    actions = [r[0] for r in connection.execute(text("SELECT action FROM finance_audit_log WHERE entity_type='announcement' AND entity_id=:i ORDER BY id"), {"i": target["id"]})]
    assert actions == ["announcement_posted", "announcement_changed", "announcement_ended"]
