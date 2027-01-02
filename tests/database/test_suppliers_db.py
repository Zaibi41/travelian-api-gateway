"""Integrations > Suppliers and Payments on the real app (migration 0046)."""

import asyncio
from datetime import datetime, timedelta, timezone

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import text

from app.core.authentication import AuthenticatedUser, require_authenticated_user
from app.db import suppliers as store
from app.db.users import ensure_user
from app.main import app
from app.services import suppliers as service

pytestmark = pytest.mark.module_access
URL = "/v1/admin/suppliers"


def sign_in(connection, role_id):
    identity = AuthenticatedUser(issuer="https://test.invalid", subject=f"sup-{role_id}", client_id="testclient")
    profile = ensure_user(connection, identity)
    connection.execute(text("UPDATE users SET role_id=:r WHERE id=:id"), {"r": role_id, "id": profile.id})
    app.dependency_overrides[require_authenticated_user] = lambda: identity


@pytest.fixture
def admin(database):
    connection, _, _ = database
    sign_in(connection, 3)
    service._settings = {}
    service.forget()
    try:
        yield TestClient(app), connection
    finally:
        app.dependency_overrides.pop(require_authenticated_user, None)
        service._settings = {}
        service.forget()


def by_code(answer):
    return {row["code"]: row for row in answer.json()["suppliers"]}


def actions(connection):
    return [tuple(r) for r in connection.execute(text("SELECT action, entity_id FROM finance_audit_log WHERE entity_type='supplier' ORDER BY id"))]


def test_list_shows_the_real_suppliers_and_no_secret_values(admin, monkeypatch):
    from pydantic import SecretStr

    from app.core.config import settings

    http, _ = admin
    monkeypatch.setattr(settings, "southair_base_url", "https://api.supplier.example")
    monkeypatch.setattr(settings, "southair_username", "the-username")
    monkeypatch.setattr(settings, "southair_password", SecretStr("the-password"))
    answer = http.get(URL)
    rows = by_code(answer)
    assert list(rows) == [s.code for s in service.SUPPLIERS]
    assert rows["southair"]["configured"] and rows["southair"]["enabled"] and rows["southair"]["health"] == "unknown"
    assert "the-password" not in answer.text and "the-username" not in answer.text and "supplier.example" not in answer.text


@pytest.mark.parametrize("role", [1, 2, 4, 5, 6])
def test_super_admin_only(admin, role):
    http, connection = admin
    sign_in(connection, role)
    assert http.get(URL).status_code == 403
    assert http.patch(f"{URL}/southair", json={"enabled": False}).status_code == 403
    assert http.put(f"{URL}/order", json={"product": "flights", "codes": [], "expected": []}).status_code == 403
    assert connection.scalar(text("SELECT count(*) FROM supplier_settings")) == 0


def test_turning_off_is_saved_audited_and_used_at_once(admin):
    http, connection = admin
    assert asyncio.run(service.enabled("southair")) is True
    assert by_code(http.patch(f"{URL}/southair", json={"enabled": False}))["southair"]["enabled"] is False
    assert asyncio.run(service.enabled("southair")) is False
    http.patch(f"{URL}/southair", json={"enabled": False})  # nothing changes: nothing more is logged
    http.patch(f"{URL}/southair", json={"enabled": True, "environment": "test"})
    assert actions(connection) == [("supplier_turned_off", "southair"), ("supplier_changed", "southair")]
    assert by_code(http.get(URL))["southair"]["environment"] == "test"
    assert http.patch(f"{URL}/nobody", json={"enabled": False}).status_code == 404
    assert http.patch(f"{URL}/southair", json={"environment": "moon"}).status_code == 422


def test_group_label_and_category_only_on_group_suppliers(admin):
    http, _ = admin
    row = by_code(http.patch(f"{URL}/skypass", json={"public_label": "  Umrah   Groups ", "category": "Umrah"}))["skypass"]
    assert (row["public_label"], row["category"]) == ("Umrah Groups", "Umrah")
    asyncio.run(service.current())
    assert service.group_labels("skypass") == {"public_label": "Umrah Groups", "category": "Umrah"}
    assert service.group_labels("al_haider") == {"public_label": None, "category": None}
    assert by_code(http.patch(f"{URL}/skypass", json={"public_label": ""}))["skypass"]["public_label"] is None
    assert http.patch(f"{URL}/kyte", json={"category": "Umrah"}).status_code == 422


def test_order_is_saved_and_a_stale_order_is_refused(admin):
    http, connection = admin
    old, new = ["southair", "sooperfare", "kyte", "hitit", "travelian_test"], ["kyte", "southair", "sooperfare", "hitit", "travelian_test"]
    http.patch(f"{URL}/kyte", json={"enabled": False})
    answer = http.put(f"{URL}/order", json={"product": "flights", "codes": new, "expected": old})
    assert [c for c in by_code(answer)][:5] == new
    assert by_code(answer)["kyte"]["enabled"] is False  # reordering keeps the switch
    assert http.put(f"{URL}/order", json={"product": "flights", "codes": old, "expected": old}).status_code == 409
    for codes in (["kyte"], old + ["skypass"], ["kyte", "kyte", "southair", "hitit", "travelian_test"]):
        assert http.put(f"{URL}/order", json={"product": "flights", "codes": codes, "expected": new}).status_code == 422
    assert actions(connection)[-1] == ("supplier_order_changed", "flights")


def test_health_follows_the_last_answer(admin, monkeypatch):
    http, _ = admin
    start = datetime.now(timezone.utc) - timedelta(minutes=10)
    store.save_health("southair", True, None, start)
    store.save_health("southair", False, "login_failed", start + timedelta(minutes=1))
    store.save_health("southair", False, "timeout", start + timedelta(minutes=2))
    row = store.health()["southair"]
    assert row["failing_since"] == start + timedelta(minutes=1) and row["last_ok_at"] == start and row["error_code"] == "timeout"
    assert service.health_state(True, row) == "failing" and service.health_state(False, row) == "not_set_up"
    store.save_health("southair", True, None, start + timedelta(minutes=3))
    row = store.health()["southair"]
    assert row["failing_since"] is None and service.health_state(True, row) == "ok"
    assert service.health_state(True, row, start + timedelta(days=2)) == "unknown"


def test_payment_gateway_off_is_not_offered(admin, monkeypatch):
    from app.services import public_booking
    from app.vendors.payments import payfast

    http, _ = admin
    monkeypatch.setattr(payfast, "payments_allowed", lambda: True)
    assert asyncio.run(public_booking.payfast_on()) is True
    http.patch(f"{URL}/payfast", json={"enabled": False})
    assert asyncio.run(public_booking.payfast_on()) is False
    assert payfast.payments_allowed() is True  # payments already made still issue


def test_without_the_database_every_supplier_is_on(monkeypatch):
    def broken():
        raise RuntimeError("no database")

    monkeypatch.setattr(service, "_load", broken)
    service._settings = {}
    service.forget()
    assert asyncio.run(service.enabled("southair")) is True
    service.forget()


def test_failing_api_is_emailed_once_after_the_wait_and_again_when_it_answers(admin):
    start, wait = datetime(2026, 12, 12, 8, 0, tzinfo=timezone.utc), timedelta(minutes=5)
    assert store.save_health("kyte", False, "timeout", start, wait) is None  # one failure isn't an outage yet
    assert store.save_health("kyte", False, "timeout", start + timedelta(minutes=4), wait) is None
    failing = store.save_health("kyte", False, "http_503", start + timedelta(minutes=5), wait)
    assert (failing.kind, failing.failing_since, failing.error_code) == ("failing", start, "http_503")
    assert store.save_health("kyte", False, "http_503", start + timedelta(minutes=9), wait) is None  # once per outage
    recovered = store.save_health("kyte", True, None, start + timedelta(minutes=12), wait)
    assert (recovered.kind, recovered.failing_since) == ("recovered", start)
    assert store.save_health("kyte", True, None, start + timedelta(minutes=13), wait) is None


def test_an_alert_that_was_not_sent_is_raised_again_by_the_next_answer(admin):
    start, wait = datetime(2026, 12, 12, 8, 0, tzinfo=timezone.utc), timedelta(minutes=5)
    store.save_health("al_ayyan", False, "timeout", start, wait)
    failing = store.save_health("al_ayyan", False, "timeout", start + timedelta(minutes=5), wait)
    store.alert_not_sent("al_ayyan", failing)
    assert store.save_health("al_ayyan", False, "timeout", start + timedelta(minutes=6), wait) == failing
    recovered = store.save_health("al_ayyan", True, None, start + timedelta(minutes=8), wait)
    store.alert_not_sent("al_ayyan", recovered)
    again = store.save_health("al_ayyan", True, None, start + timedelta(minutes=9), wait)
    assert (again.kind, again.failing_since) == ("recovered", start)


def test_a_blip_that_answers_again_is_never_emailed(admin):
    start, wait = datetime(2026, 12, 12, 8, 0, tzinfo=timezone.utc), timedelta(minutes=5)
    assert store.save_health("hitit", False, "timeout", start, wait) is None
    assert store.save_health("hitit", True, None, start + timedelta(minutes=2), wait) is None  # never alerted: no "working again"
    assert store.save_health("hitit", False, "timeout", start + timedelta(minutes=6), wait) is None  # a new outage starts here
    assert store.save_health("hitit", False, "timeout", start + timedelta(minutes=10), wait) is None


def test_the_emails_name_the_supplier_and_go_through_the_staff_email(monkeypatch):
    sent = []
    monkeypatch.setattr("app.services.notifications._send_email_reporting", lambda subject, body, html=None: sent.append((subject, body)) or (True, "sent"))
    since = datetime.now(timezone.utc) - timedelta(minutes=7)
    service._email("kyte", store.HealthChange("failing", since, "http_503"))
    service._email("kyte", store.HealthChange("recovered", since, None))
    name = service.BY_CODE["kyte"].name
    assert sent[0][0] == f"API failing: {name}" and "failed every call for 7 minutes" in sent[0][1] and "Last error: http_503" in sent[0][1]
    assert sent[1][0] == f"API working again: {name}" and "PKT" in sent[1][1]


# ---------- Testing / Live status (issue 377, migration 0063) ----------

def test_status_starts_by_the_built_in_list_and_is_changed_audited_and_used_at_once(admin):
    http, connection = admin
    rows = by_code(http.get(URL))
    assert {code: rows[code]["status"] for code in ("kyte", "hitit", "al_ayyan", "southair", "dhillu_sahi", "ratehawk")} == {
        "kyte": "testing", "hitit": "testing", "al_ayyan": "testing", "southair": "live", "dhillu_sahi": "live", "ratehawk": "live"}
    assert rows["kyte"]["environment"] in ("live", "test")  # the supplier's own system, separate from the status
    asyncio.run(service.current())
    assert service.is_testing("kyte") and not service.visible_to("kyte", "agency_owner") and service.visible_to("kyte", "admin")
    assert by_code(http.patch(f"{URL}/kyte", json={"status": "live"}))["kyte"]["status"] == "live"
    asyncio.run(service.current())  # the next search reads it at once (the cache was dropped)
    assert not service.is_testing("kyte") and service.visible_to("kyte", "agency_owner")
    http.patch(f"{URL}/kyte", json={"status": "live"})  # no change: nothing more is logged
    assert actions(connection) == [("supplier_changed", "kyte")]
    before, after = connection.execute(text("SELECT before, after FROM finance_audit_log WHERE entity_type='supplier'")).one()
    assert before == {"status": "testing"} and after == {"status": "live"}
    assert by_code(http.patch(f"{URL}/kyte", json={"status": "testing"}))["kyte"]["status"] == "testing"
    assert by_code(http.patch(f"{URL}/southair", json={"status": "testing"}))["southair"]["status"] == "testing"
    assert http.patch(f"{URL}/kyte", json={"status": "beta"}).status_code == 422
    assert http.patch(f"{URL}/payfast", json={"status": "testing"}).status_code == 422  # payment gateways have no status


@pytest.mark.parametrize("role", [1, 2, 4, 5, 6])
def test_only_super_admin_changes_the_status(admin, role):
    http, connection = admin
    sign_in(connection, role)
    assert http.patch(f"{URL}/kyte", json={"status": "live"}).status_code == 403
    assert connection.scalar(text("SELECT count(*) FROM supplier_settings")) == 0


def test_reordering_keeps_the_status_of_a_supplier_without_a_row(admin):
    http, _ = admin
    old, new = ["southair", "sooperfare", "kyte", "hitit", "travelian_test"], ["kyte", "southair", "sooperfare", "hitit", "travelian_test"]
    answer = http.put(f"{URL}/order", json={"product": "flights", "codes": new, "expected": old})
    assert (by_code(answer)["kyte"]["status"], by_code(answer)["southair"]["status"]) == ("testing", "live")


def test_migration_0063_adds_the_status_and_keeps_existing_rows_testing_where_needed(database):
    import sqlalchemy as sa
    from alembic import command

    connection, _, config = database
    command.downgrade(config, "0062_agency_website")
    assert "status" not in {c["name"] for c in sa.inspect(connection).get_columns("supplier_settings")}
    connection.execute(text("INSERT INTO supplier_settings (code, enabled) VALUES ('kyte', false), ('southair', false), ('al_ayyan', true)"))
    command.upgrade(config, "head")
    assert dict(connection.execute(text("SELECT code, status FROM supplier_settings")).all()) == {
        "kyte": "testing", "southair": "live", "al_ayyan": "testing"}
    assert connection.scalar(text("SELECT enabled FROM supplier_settings WHERE code='kyte'")) is False  # nothing else changed
    with pytest.raises(sa.exc.IntegrityError), connection.begin_nested():
        connection.execute(text("UPDATE supplier_settings SET status='beta'"))
    command.downgrade(config, "0062_agency_website")
    assert "status" not in {c["name"] for c in sa.inspect(connection).get_columns("supplier_settings")}
    command.upgrade(config, "head")


def test_show_test_fares_is_off_until_a_super_admin_turns_it_on_and_is_audited(admin):
    client, connection = admin
    assert client.get(f"{URL}/group-test-fares").json() == {"show": False}
    assert client.put(f"{URL}/group-test-fares", json={"show": True}).json() == {"show": True}
    assert client.get(f"{URL}/group-test-fares").json() == {"show": True}
    assert asyncio.run(service.enabled(service.GROUP_TEST_FARES_SWITCH))
    assert connection.scalar(text("SELECT action FROM finance_audit_log WHERE entity_id = 'group_test_fares'")) == "supplier_turned_on"
    assert client.put(f"{URL}/group-test-fares", json={"show": False}).json() == {"show": False}
    sign_in(connection, 2)
    assert client.get(f"{URL}/group-test-fares").status_code == 403
    assert client.put(f"{URL}/group-test-fares", json={"show": True}).status_code == 403
