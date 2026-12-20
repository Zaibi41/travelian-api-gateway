"""travelian#388: group suppliers get the API failing / working again emails without waiting for a search."""

import asyncio
from datetime import datetime, timedelta, timezone
from unittest.mock import AsyncMock

import pytest

from app.core.config import settings
from app.db import suppliers as store
from app.services import group_ticketing, suppliers
from app.services import supplier_health_check as check

NOW = datetime(2026, 12, 20, 10, 0, tzinfo=timezone.utc)


def row(ok=False, alerted=None, checked=NOW):
    return {"ok": ok, "alerted_at": alerted, "checked_at": checked}


@pytest.fixture
def world(monkeypatch):
    calls = {"al_ayyan": AsyncMock(side_effect=RuntimeError("down")), "skypass": AsyncMock(return_value=[])}
    state = {"rows": {}, "stored": {}, "recorded": []}
    monkeypatch.setattr(settings, "supplier_failing_alert_minutes", 5)
    monkeypatch.setattr(group_ticketing, "get_group_inventory_vendors", lambda: list(calls.items()))
    monkeypatch.setattr(store, "health", lambda: state["rows"])
    monkeypatch.setattr(suppliers, "current", AsyncMock(side_effect=lambda: state["stored"]))
    monkeypatch.setattr(suppliers, "record_now", lambda *answer: state["recorded"].append(answer))
    return calls, state


def run():
    return asyncio.run(check.run_once(NOW))


def test_healthy_and_never_used_suppliers_are_not_called(world):
    calls, state = world
    state["rows"] = {"skypass": row(ok=True)}
    assert run() == "Nothing to check"
    assert not calls["skypass"].called and not calls["al_ayyan"].called


def test_a_failing_supplier_is_asked_again_and_its_answer_recorded(world):
    calls, state = world
    state["rows"] = {"al_ayyan": row(), "skypass": row()}
    assert run() == "2 checked, 1 failing"
    assert state["recorded"] == [("al_ayyan", False, "upstream_error"), ("skypass", True, None)]


@pytest.mark.parametrize("age, called", [(1, False), (5, True)])
def test_after_the_failing_email_it_is_asked_less_often(world, age, called):
    calls, state = world
    state["rows"] = {"al_ayyan": row(alerted=NOW - timedelta(minutes=30), checked=NOW - timedelta(minutes=age))}
    run()
    assert calls["al_ayyan"].called is called


def test_an_unsent_working_again_email_is_tried_again(world):
    calls, state = world
    state["rows"] = {"skypass": row(ok=True, alerted=NOW - timedelta(minutes=30))}
    run()
    assert state["recorded"] == [("skypass", True, None)]


def test_a_supplier_turned_off_is_not_called(world):
    calls, state = world
    state["rows"], state["stored"] = {"al_ayyan": row()}, {"al_ayyan": {"enabled": False}}
    run()
    assert not calls["al_ayyan"].called


def test_nothing_is_called_when_alerts_are_off(world, monkeypatch):
    calls, state = world
    state["rows"] = {"al_ayyan": row()}
    monkeypatch.setattr(settings, "supplier_failing_alert_minutes", 0)
    assert run() == "API alerts are off" and not calls["al_ayyan"].called


@pytest.mark.parametrize("sent", [True, False])
def test_an_alert_whose_email_did_not_go_is_unmarked(monkeypatch, sent):
    change, undone = store.HealthChange("failing", NOW, "timeout"), []
    monkeypatch.setattr(store, "save_health", lambda *args: change)
    monkeypatch.setattr(store, "alert_not_sent", lambda *args: undone.append(args))
    monkeypatch.setattr("app.services.notifications._send_email_reporting", lambda *args: (sent, "x"))
    suppliers._write("al_ayyan", False, "timeout")
    assert undone == ([] if sent else [("al_ayyan", change)])
