"""Ticket records (gateway#94) on real PostgreSQL: issue time and issuer, and the Bookings search."""

from datetime import datetime, timedelta, timezone
from unittest.mock import patch

from alembic import command
from sqlalchemy import text

from app.core.field_visibility import ALL
from app.db import booking_people, finance_ops as ops, supplier_ledger as ledger, ticket_records
from app.db.bookings import list_dashboard_bookings
from app.services import admin_bookings
from tests.database.test_booking_people import ACTOR, save
from tests.database.test_finance_ops_db import FIN, RS, finance_user, sale  # noqa: F401 - fixture
from tests.database.test_issuance import APPROVER, ISSUED, FakeSouthair, held, issue  # noqa: F401 - held is a fixture
from tests.southair.fixtures import pnr_info


def listed(now=None, **query):
    tickets = ticket_records.read()
    matched = ticket_records.search(query["q"]) if query.get("q") else set()
    return admin_bookings.build_list(list_dashboard_bookings(), admin_bookings.BookingListQuery(**query),
                                     now or datetime.now(timezone.utc), 24, ALL, tickets=tickets, matched=matched)


def test_issuing_records_time_and_issuer_per_ticket(held):  # noqa: F811
    connection, reference = held
    assert ticket_records.read() == {}
    assert listed().cards.issued_today == 0
    connection.execute(text("UPDATE users SET display_name = 'Issuing Officer' WHERE id = :i"), {"i": ACTOR})
    issue(reference, FakeSouthair([pnr_info(), ISSUED]))

    tickets = ticket_records.read(reference)[reference]
    assert [t.number for t in tickets] == ["2147483647001", "2147483647002"]
    assert all(t.issued_at and t.issued_by_user_id == ACTOR and t.issued_by == "Issuing Officer" for t in tickets)

    result = listed()
    assert result.items[0].ticket_numbers == ["2147483647001", "2147483647002"]
    assert result.cards.issued_today == 1
    assert [o.value for o in result.filter_options.issuers] == [ACTOR]
    assert listed(issued_by=ACTOR).total == 1 and listed(issued_by="someone-else").total == 0
    assert listed(card="issued_today").total == 1
    assert listed(now=datetime(2030, 1, 1, tzinfo=timezone.utc), card="issued_today").total == 0

    detail = admin_bookings.build_detail(list_dashboard_bookings()[0], ALL, booking_people.read(reference))
    assert detail.passengers[0].ticket_issued_at is None  # only the admin route adds them: agencies never see staff names
    admin_bookings.add_ticket_issue(detail, tickets)
    assert detail.passengers[0].ticket_issued_by and detail.passengers[0].ticket_issued_at


def test_search_by_ticket_number_passenger_name_and_phone(database):
    connection, metadata, _ = database
    reference = save(connection, metadata)
    connection.execute(text("UPDATE booking_travelers SET ticket_number = '214-7483647001' WHERE position = 0"))
    name = connection.execute(text("SELECT first_name || ' ' || last_name FROM booking_travelers WHERE position = 0")).scalar()
    code, phone = connection.execute(text("SELECT phone_code, phone FROM booking_customers")).one()

    for q in ("2147483647001", "214-7483", name.lower(), name.lower().split()[-1], phone, "0" + phone, f"+{code} {phone}"):
        assert listed(q=q.lower()).total == 1, q
    for q in ("9999999999", "nobody here", "%", "_"):
        assert listed(q=q).total == 0, q
    assert ticket_records.search("2147483647001") == {reference}


def test_migration_fills_tickets_already_issued_from_the_audit_events(held):  # noqa: F811
    connection, reference = held
    from alembic.config import Config

    issue(reference, FakeSouthair([pnr_info(), ISSUED]))
    before = ticket_records.read(reference)[reference]
    config = Config("alembic.ini")
    config.attributes["connection"] = connection
    command.downgrade(config, "0085_sale_date_old_sale")
    command.upgrade(config, "head")
    after = ticket_records.read(reference)[reference]
    started = connection.execute(text("SELECT actor_user_id, created_at FROM booking_events WHERE action = 'issuance_started'")).one()
    assert [t.number for t in after] == [t.number for t in before]
    assert {(t.issued_by_user_id, t.issued_at) for t in after} == {(started.actor_user_id, started.created_at)}


def test_ticket_sale_entries_are_found_and_counted_without_an_issuer(database):
    ledger.set_opening(FIN, "airsial", 500_000 * RS, datetime.now(timezone.utc) - timedelta(days=2))
    entry = ops.create_sale(FIN, sale(passengers=(ops.Passenger("Zainab Noor", "999-1234567890", 50_000 * RS, 52_000 * RS),),
                                      issued_at=datetime.now(timezone.utc)), finance_role=True)
    reference = f"TSE-{entry.number}"
    assert ticket_records.search("999-1234567890") == {reference}
    assert ticket_records.search("zainab") == {reference}
    ticket, = ticket_records.read()[reference]
    assert ticket.number == "999-1234567890" and ticket.issued_at and ticket.issued_by_user_id is None
