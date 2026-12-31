"""gateway#91: the creator and a Ticket Sale Entry's flight are read from the database for the Bookings filters."""

from datetime import timedelta

import sqlalchemy as sa

from app.api.routes.admin_dashboard import ticket_sale_rows
from app.core.field_visibility import ALL
from app.db import bookings as booking_store, finance_ops as ops, supplier_ledger as ledger
from app.services import admin_bookings
from tests.database.test_dashboard_ticket_sales_db import FINANCE_VIEWER, NOW
from tests.database.test_finance_ops_db import FIN, RS, finance_user, sale  # noqa: F401 - fixture


def test_creator_and_sale_flight_reach_the_list(database):
    connection, _, _ = database
    ledger.set_opening(FIN, "airsial", 500_000 * RS, NOW - timedelta(days=2))
    entry = ops.create_sale(FIN, sale(airline="Airblue", travel_date=NOW.date(), return_date=NOW.date() + timedelta(days=5),
                                      trip_type="return"), finance_role=True)
    connection.execute(sa.text(
        "INSERT INTO bookings (id, reference, product, created_by_user_id, booking_status, payment_status, issuance_status, currency,"
        " total_minor, supplier_cost_minor) VALUES ('b-91', 'TRV-91', 'flight', :u, 'held', 'unpaid', 'not_issued', 'PKR', 100, 90)"),
        {"u": FIN.user_id})
    connection.execute(sa.text("UPDATE users SET display_name = NULL, email = 'maker@example.test' WHERE id = :u"), {"u": FIN.user_id})

    rows = booking_store.list_dashboard_bookings() + ticket_sale_rows(FINANCE_VIEWER)
    query = admin_bookings.BookingListQuery(created_by=FIN.user_id)
    listed = admin_bookings.build_list(rows, query, NOW, 2, ALL, back_office=True)
    items = {item.booking_id: item for item in listed.items}

    assert set(items) == {"TRV-91", f"TSE-{entry.number}"}
    # no display name: the email, for bookings and Ticket Sale Entries alike
    assert {item.created_by_name for item in listed.items} == {"maker@example.test"} and items["TRV-91"].ttl == "no_limit"
    assert [(o.value, o.label) for o in listed.filter_options.created_by] == [(FIN.user_id, "maker@example.test")]
    found = items[f"TSE-{entry.number}"]
    assert (found.airline_name, found.route, found.travel_date, found.trip_type) == ("Airblue", "LHE → JED", NOW.date(), "return")
