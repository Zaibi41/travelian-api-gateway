"""Pushing to main deploys the code; migrations 0086-0090 are run by hand afterwards. What staff do in between must work on
the old schema, and the migrations must then fill in what was issued meanwhile."""

from datetime import datetime, timezone

from alembic import command
from sqlalchemy import text

from app.core.field_visibility import ALL
from app.db import booking_owners, booking_people, supplier_bookings, ticket_records
from app.db.bookings import list_dashboard_bookings
from app.services import admin_bookings
from tests.database.test_booking_people import ACTOR
from tests.database.test_issuance import ISSUED, FakeSouthair, held, issue  # noqa: F401 - held is a fixture
from tests.southair.fixtures import pnr_info

BEFORE = "0085_sale_date_old_sale"


def test_issuing_recording_saving_and_listing_work_before_the_migrations(held):  # noqa: F811
    connection, reference = held
    from alembic.config import Config

    config = Config("alembic.ini")
    config.attributes["connection"] = connection
    command.downgrade(config, BEFORE)

    issue(reference, FakeSouthair([pnr_info(), ISSUED]))
    state = connection.execute(text("SELECT issuance_status, booking_status FROM bookings")).one()
    assert tuple(state) == ("issued", "ticket_issued")
    tickets, issue_records = ticket_records.read_all()
    assert not issue_records and [t.number for t in tickets[reference]] == ["2147483647001", "2147483647002"]
    assert all(t.issued_at is None and t.issued_by_user_id is None for t in tickets[reference])

    booking_id = connection.scalar(text("SELECT id FROM bookings"))
    ticket_records.stamp_number(connection, booking_id, 0, "2147483647009", ACTOR)  # group: recording a number
    supplier_bookings.save_breakdown(connection, booking_id, {"booked_minor": 100})  # booking: the price is skipped

    owners = booking_owners.read()
    rows = list_dashboard_bookings()
    listed = admin_bookings.build_list(rows, admin_bookings.BookingListQuery(product="flight"), datetime.now(timezone.utc), 2, ALL,
                                       back_office=True, owners=owners, tickets=tickets, issue_records=issue_records)
    assert owners is None and listed.total == 1 and listed.items[0].ticket_numbers
    assert listed.cards.unassigned is None and listed.cards.issued_today is None and listed.filter_options.issuers is None
    detail = admin_bookings.build_detail(rows[0], ALL, booking_people.read(reference))
    assert detail.fare.booked_price is None and detail.source_type is None

    command.upgrade(config, "head")
    after = ticket_records.read(reference)[reference]
    assert all(t.issued_at and t.issued_by_user_id == ACTOR for t in after)
