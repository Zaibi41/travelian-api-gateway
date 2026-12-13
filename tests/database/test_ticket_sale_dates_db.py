"""Ticket Sale Entry: Booked on, Issued on, ticketing deadline, supplier booking reference (travelian#317, migration 0056)."""

import asyncio
from datetime import date, datetime, timedelta, timezone

import pytest

from app.db import finance_ops as ops, supplier_ledger as ledger
from app.services import notifications, ticket_deadlines
from tests.database.test_finance_ops_db import FIN, RS, balance, finance_user, refused_code, sale  # noqa: F401 - fixture

NOW = datetime.now(timezone.utc)


@pytest.mark.parametrize(("overrides", "problem"), [
    ({"booked_at": None}, "Enter when the ticket was booked (Booked on)."),
    ({"booked_at": NOW + timedelta(hours=1)}, "Booked on can't be in the future."),
    ({"issued_at": None}, "Enter when the ticket was issued (Issued on)."),
    ({"issued_at": NOW + timedelta(hours=1)}, "Issued on can't be in the future."),
    ({"booked_at": NOW - timedelta(hours=1), "issued_at": NOW - timedelta(hours=2)}, "Issued on can't be earlier than Booked on."),
    ({"ticket_status": "on_hold", "ticketing_deadline": None}, "Enter the ticketing deadline for the ticket on hold."),
])
def test_date_rules(database, overrides, problem):
    assert problem in ops.preview_sale(sale(**overrides), confirmed=True).problems


def test_issued_on_only_when_issued_and_the_deadline_only_on_hold(database):
    held = ops.create_sale(FIN, sale(ticket_status="on_hold", supplier_booking_ref="  SPA-ZCP "), finance_role=True)
    assert held.issued_at is None and held.ticketing_deadline is not None and held.supplier_booking_ref == "SPA-ZCP"
    issued = ops.create_sale(FIN, sale(), finance_role=True)
    assert issued.issued_at is not None and issued.ticketing_deadline is None and issued.booked_at is not None
    assert issued.submitted_at >= issued.issued_at  # Entry created is the system's own time, kept apart


def test_the_list_filters_by_issue_date(database):
    earlier = NOW - timedelta(days=3)
    old = ops.create_sale(FIN, sale(booked_at=earlier - timedelta(hours=2), issued_at=earlier), finance_role=True)
    new = ops.create_sale(FIN, sale(), finance_role=True)
    found = [s.id for s in ops.list_sales(issued_from=earlier - timedelta(hours=1), issued_to=earlier + timedelta(hours=1))]
    assert old.id in found and new.id not in found
    assert new.id in [s.id for s in ops.list_sales(issued_from=NOW - timedelta(hours=1))]


def test_the_supplier_ledger_dates_an_entry_by_issued_on(database):
    ledger.set_opening(FIN, "airsial", 100_000 * RS, NOW - timedelta(days=2))
    backdated = sale(booked_at=NOW - timedelta(days=4), issued_at=NOW - timedelta(days=3))
    assert any(e.startswith("Not deduct anything from AirSial's balance: the ticket was issued before") for e in ops.preview_sale(backdated, confirmed=True).effects)
    before_tracking = ops.create_sale(FIN, backdated, finance_role=True)
    counted = ops.create_sale(FIN, sale(issued_at=NOW - timedelta(minutes=2)), finance_role=True)
    assert balance("airsial") == 40_000 * RS  # only the entry issued after tracking started
    items = {i.ticket_sale_number: i for i in ledger.ledger("airsial")[2] if i.ticket_sale_number}
    assert items[before_tracking.number].at == before_tracking.issued_at and not items[before_tracking.number].counted
    assert items[counted.number].counted


def test_whatsapp_shows_booked_on_and_ticket_issued(database):
    entry = ops.create_sale(FIN, sale(supplier_id="skypass", ticket_status="awaiting_final_pnr", supplier_payment="unpaid", pnr="GRP123",
                                      airline="Saudia", flight_number="SV739", departure_at=NOW + timedelta(days=3)), finance_role=True)
    issued = datetime(2026, 12, 1, 9, 30, tzinfo=timezone.utc)  # 14:30 PKT
    ops.record_final_pnr(FIN, entry.id, final_pnr="X7K9PQ", tickets={}, ticket_pdf_key=None, own_user_id=None,
                         issued_at=max(issued, entry.booked_at))  # type: ignore[type-var]
    text = ops.whatsapp_message(entry.id, None).text
    assert "Booked on: " in text and "Ticket issued: " in text


def test_a_deadline_alerts_once_two_hours_before(database, monkeypatch):
    recorded, emailed = [], []
    monkeypatch.setattr(notifications, "_record", lambda kind, ref, title, details: recorded.append((kind, ref, title, details)) or "n1")
    monkeypatch.setattr(notifications, "_send_email", lambda subject, body, html=None: emailed.append(subject) or False)
    soon = ops.create_sale(FIN, sale(ticket_status="on_hold", ticketing_deadline=NOW + timedelta(minutes=90)), finance_role=True)
    ops.create_sale(FIN, sale(ticket_status="on_hold", ticketing_deadline=NOW + timedelta(hours=5)), finance_role=True)
    assert asyncio.run(ticket_deadlines.run_once(NOW)) == "1 alerted"
    assert [(k, r) for k, r, *_ in recorded] == [("ticket_deadline", f"TSE-{soon.number}")]
    assert "AirSial" not in recorded[0][2] and "airsial" not in str(recorded[0][3])  # no supplier names (field visibility)
    assert emailed and asyncio.run(ticket_deadlines.run_once(NOW)) == "0 alerted"  # once per deadline




def test_a_date_correction_says_when_it_moves_the_balance(database):
    ledger.set_opening(FIN, "airsial", 100_000 * RS, NOW - timedelta(days=2))
    entry = ops.create_sale(FIN, sale(), finance_role=True)
    assert balance("airsial") == 40_000 * RS
    backdated = sale(booked_at=NOW - timedelta(days=4), issued_at=NOW - timedelta(days=3))
    preview = ops.preview_correction(entry.id, backdated, FIN)
    assert any(e.startswith("Give Rs 60,000 back to AirSial's balance") for e in preview.effects)
    ops.correct_sale(FIN, entry.id, backdated, "Issued earlier than recorded")
    assert balance("airsial") == 100_000 * RS


def test_staff_without_finance_are_not_told_the_tracking_date(database):
    ledger.set_opening(FIN, "airsial", 100_000 * RS, NOW - timedelta(days=2))
    backdated = sale(booked_at=NOW - timedelta(days=4), issued_at=NOW - timedelta(days=3))
    effects = ops.preview_sale(backdated, confirmed=False).effects
    assert not any("tracking" in e for e in effects) and any("when Finance confirms it" in e for e in effects)
