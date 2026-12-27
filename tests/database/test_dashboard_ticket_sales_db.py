"""Issue 320: Ticket Sale Entries count on the Admin Dashboard and in Finance > Reports, like bookings, and nothing twice."""

from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

import sqlalchemy as sa

from app.api.routes.admin_dashboard import ticket_sale_rows
from app.core.field_visibility import ALL, NONE, BackOfficeUser, resolve_actions
from app.db import finance, finance_ops as ops, payment_accounts, supplier_ledger as ledger
from app.services import admin_dashboard as figures, finance_reports
from tests.database.test_finance_ops_db import FIN, RS, finance_user, sale  # noqa: F401 - fixture
from tests.database.test_ticket_sale_purchase_db import group

NOW = datetime.now(ZoneInfo("Asia/Karachi"))
FINANCE_VIEWER = BackOfficeUser(FIN.user_id, "super_admin", ALL, resolve_actions("super_admin", set()))
OTHER_STAFF = BackOfficeUser("22222222-2222-4222-8222-222222222222", "staff", NONE)
STAFF = finance.Actor(FIN.user_id, "staff")


def summary(rows, **query):
    return figures.build_summary(rows, figures.DashboardQuery(**query), NOW, 2, True, profit_loader=finance_reports.profits)


def test_entries_count_in_the_dashboard_and_reports_once(database):
    ledger.set_opening(FIN, "airsial", 500_000 * RS, NOW - timedelta(days=2))
    ledger.set_opening(FIN, "skypass", 500_000 * RS, NOW - timedelta(days=2))
    account = payment_accounts.add("bank_transfer", "UBL").id
    paid = ops.create_sale(FIN, sale(received_minor=62_000 * RS, payment_account_id=account), finance_role=True)  # TSE: 2,000 profit
    part = ops.create_sale(FIN, group(received_minor=100_000 * RS, payment_account_id=account), finance_role=True)  # 130,000 sale, 10,000 profit
    pending = ops.create_sale(STAFF, sale(cost_minor=10_000 * RS, sale_minor=11_000 * RS), finance_role=False)  # saved, not yet confirmed
    on_hold = ops.create_sale(FIN, sale(ticket_status="on_hold", ticketing_deadline=NOW + timedelta(days=1)), finance_role=True)
    gone = ops.create_sale(FIN, sale(cost_minor=1_000 * RS, sale_minor=1_500 * RS), finance_role=True)
    ops.delete_sale(FIN, gone.id, "Entered twice")
    wrong = ops.create_sale(FIN, sale(cost_minor=5_000 * RS, sale_minor=6_000 * RS), finance_role=True)
    ops.correct_sale(FIN, wrong.id, sale(cost_minor=5_000 * RS, sale_minor=7_000 * RS), "Sale was wrong")  # reversed + corrected

    assert ticket_sale_rows(OTHER_STAFF) == []  # staff without Finance: only entries they submitted, as on Ticket Sale Entry
    rows = {row.booking_id: row for row in ticket_sale_rows(FINANCE_VIEWER)}
    assert set(rows) == {f"TSE-{n}" for n in (paid.number, part.number, pending.number, on_hold.number, wrong.number + 1)}
    assert rows[f"TSE-{part.number}"].product == "group" and rows[f"TSE-{paid.number}"].product == "flight"

    business = summary(list(rows.values())).business
    assert business.total_bookings == 5 and business.held == 1
    assert business.paid == 1  # only the fully received one
    assert business.issued_tickets == 3  # issued ones; the group ticket awaits its final PNR and the hold isn't issued
    # Sales: everything sold (issued or awaiting the final PNR), not the hold: 62,000 + 130,000 + 11,000 + 7,000.
    assert business.total_sales[0].amount_minor == 210_000 * RS
    assert business.gross_profit[0].amount_minor == (2_000 + 10_000 + 1_000 + 2_000) * RS
    split = {p.product: p for p in business.by_product}
    assert split["group"].total_bookings == 1 and split["group"].issued_tickets == 0
    assert split["flight"].total_bookings == 4

    needs = summary(list(rows.values())).needs_action
    assert needs.payment_pending == 3  # the part-paid group sale, the pending one and the corrected one: money still to collect
    queue = figures.build_attention_queue(list(rows.values()), figures.DashboardQuery(), NOW, 2, 50)
    assert {item.booking_id for item in queue.items} == {f"TSE-{part.number}", f"TSE-{pending.number}", f"TSE-{wrong.number + 1}"}
    assert summary(list(rows.values()), product="group").business.total_bookings == 1
    report = figures.build_booking_report(list(rows.values()), "all", NOW)
    assert sum(b.bookings for b in report.buckets) == 5 and sum(b.issued for b in report.buckets) == 3

    # Finance > Reports: the same rows, the same sales and profit; money still owed is a receivable.
    from app.api.routes.finance import build_report
    from tests.database.test_finance_reports_db import ADMIN

    report = build_report(ADMIN, None, None, "day", None)
    assert report.totals.bookings == 4 and report.totals.sales.amount_minor == 210_000 * RS
    assert report.totals.profit.amount_minor == 15_000 * RS
    owed = {r.booking_reference: r.due.amount_minor for r in report.receivables}
    assert owed[f"TSE-{part.number}"] == 30_000 * RS and f"TSE-{paid.number}" not in owed


def test_bookings_list_holds_the_same_entries_as_the_dashboard_card(database):
    """Frontend issue 368: the dashboard's Payment pending card, the Bookings chip and the Bookings list agree."""
    import asyncio

    from app.api.routes import admin_bookings
    from app.api.routes.admin_dashboard import _read_bookings

    ledger.set_opening(FIN, "airsial", 500_000 * RS, NOW - timedelta(days=2))
    ledger.set_opening(FIN, "skypass", 500_000 * RS, NOW - timedelta(days=2))
    account = payment_accounts.add("bank_transfer", "UBL").id
    ops.create_sale(FIN, sale(received_minor=62_000 * RS, payment_account_id=account), finance_role=True)  # fully paid: not pending
    flight = ops.create_sale(STAFF, sale(cost_minor=10_000 * RS, sale_minor=11_000 * RS), finance_role=False)  # owes money
    grp = ops.create_sale(FIN, group(received_minor=100_000 * RS, payment_account_id=account), finance_role=True)  # Group, part paid

    def listing(viewer, **given):
        args = dict(product=None, period="all", date_type="created", q=None, booking_status=None, payment_status=None,
                    issuance_status=None, provider=None, agency=None, card=None, limit=50, offset=0)
        return asyncio.run(admin_bookings.list_bookings(viewer, **{**args, **given}))

    dashboard = summary(_read_bookings(FINANCE_VIEWER)).needs_action.payment_pending
    assert dashboard == 2  # the Flights entry and the Group entry
    flights = listing(FINANCE_VIEWER, product="flight")
    assert flights.cards.payment_pending == 1
    pending = listing(FINANCE_VIEWER, product="flight", card="payment_pending")
    assert [i.booking_id for i in pending.items] == [f"TSE-{flight.number}"] and pending.total == 1
    assert {i.booking_id for i in flights.items} == {f"TSE-{flight.number}", f"TSE-{flight.number - 1}"}
    # The Group tab counts and lists its own entry; All Bookings, which the card opens, has both (travelian#368).
    group_tab = listing(FINANCE_VIEWER, product="group")
    assert [i.booking_id for i in group_tab.items] == [f"TSE-{grp.number}"] and group_tab.cards.payment_pending == 1
    everything = listing(FINANCE_VIEWER, card="payment_pending")
    assert everything.total == everything.cards.payment_pending == dashboard
    assert flights.items[0].amount is not None and not hasattr(flights.items[0], "supplier_cost")
    # Staff without Finance: only their own entries, as on the dashboard.
    own = listing(OTHER_STAFF, product="flight")
    assert own.items == [] and own.cards.payment_pending == 0
    # Other cards: an entry is counted as the dashboard counts it; the card filter lists exactly what a card counts.
    assert flights.cards.all_bookings == 2 and flights.cards.unpaid == 1
    assert listing(FINANCE_VIEWER, product="flight", card="unpaid").total == flights.cards.unpaid


def test_one_entry_read_only_with_its_history_and_only_what_the_viewer_may_see(database):
    """Frontend issue 472: the details page a Bookings row opens."""
    import asyncio

    import pytest
    from fastapi import HTTPException

    from app.api.routes.finance_ops import sale_detail

    ledger.set_opening(FIN, "airsial", 500_000 * RS, NOW - timedelta(days=2))
    first = ops.create_sale(FIN, sale(pnr=None), finance_role=True)
    corrected = ops.correct_sale(FIN, first.id, sale(pnr="EOTU4F", cost_minor=50_000 * RS), "Cost was wrong")

    def read(viewer, number):
        return asyncio.run(sale_detail(viewer, number))

    view = read(FINANCE_VIEWER, corrected.number)
    assert (view.number, view.pnr, view.corrects_number, view.state) == (corrected.number, "EOTU4F", first.number, "confirmed")
    assert view.cost.amount_minor == 50_000 * RS and view.profit.amount_minor == 12_000 * RS and view.purchased_from
    assert [e.label for e in view.history] == ["Saved and confirmed", "Reversed", "Saved as a correction"]
    assert view.history[-1].reason == "Cost was wrong" and view.editable.id == corrected.id and view.can_void
    old = read(FINANCE_VIEWER, first.number)
    assert old.state == "reversed" and old.corrected_by_number == corrected.number and old.editable is None and not old.can_void
    assert len(old.history) == 3

    # The submitter without the cost and margin or supplier names permissions: neither is sent, nor any Edit or Void.
    own = read(BackOfficeUser(FIN.user_id, "staff", NONE), corrected.number).model_dump(exclude_none=True)
    assert not {"cost", "profit", "purchased_from", "supplier_type", "editable"} & set(own)
    assert own["can_void"] is False and "cost" not in own["passengers"][0]
    for viewer, number in ((OTHER_STAFF, corrected.number), (FINANCE_VIEWER, 999_999)):  # someone else's, and none
        with pytest.raises(HTTPException) as error:
            read(viewer, number)
        assert error.value.status_code == 404
    voided = ops.delete_sale(FIN, corrected.id, "Entered twice")
    after = read(FINANCE_VIEWER, voided.number)
    assert after.state == "deleted" and after.history[-1].label == "Voided" and not after.can_void


def test_agency_roles_are_refused_the_entry(database):
    """Frontend issue 472: agency owners and staff get nothing from the ticket sale addresses."""
    from fastapi.testclient import TestClient

    from app.core.authentication import AuthenticatedUser, require_authenticated_user
    from app.main import app

    connection, _, _ = database
    roles = dict(connection.execute(sa.text("SELECT name, id FROM roles")).all())
    connection.execute(sa.text("INSERT INTO agencies (id, name, status) VALUES ('ag-472', 'ag-472', 'active')"))
    connection.execute(sa.text("INSERT INTO users (id, cognito_issuer, cognito_sub, role_id, email, display_name)"
                               " VALUES ('owner-472', 'https://test.invalid', 'owner-472', :r, 'o@x.pk', 'Owner')"), {"r": roles["agency_owner"]})
    connection.execute(sa.text("INSERT INTO agency_cognito_assignments (agency_id, issuer, subject, user_id)"
                               " VALUES ('ag-472', 'https://test.invalid', 'owner-472', 'owner-472')"))
    app.dependency_overrides[require_authenticated_user] = lambda: AuthenticatedUser(issuer="https://test.invalid", subject="owner-472", client_id="c")
    try:
        http = TestClient(app)
        for path in ("/v1/admin/finance/ticket-sales", "/v1/admin/finance/ticket-sales/entry/1"):
            assert http.get(path).status_code == 403, path
    finally:
        app.dependency_overrides.pop(require_authenticated_user, None)


def test_test_bookings_are_counted_apart_not_in_the_cards(database):
    """Frontend issue 469: the pages say how many test bookings they leave out."""
    from dataclasses import replace

    from app.services import admin_bookings

    ledger.set_opening(FIN, "airsial", 500_000 * RS, NOW - timedelta(days=2))
    ops.create_sale(FIN, sale(), finance_role=True)
    real = ticket_sale_rows(FINANCE_VIEWER)
    rows = real + [replace(real[0], booking_id="TRV-TEST-X", provider="travelian_test")]
    query = admin_bookings.BookingListQuery(product=None, period="all", date_type="created", q=None, booking_status=None, payment_status=None,
                                            issuance_status=None, provider=None, agency=None, card=None, limit=50, offset=0)
    listed = admin_bookings.build_list(rows, query, NOW, 2, ALL)
    counted = figures.build_counted_summary(rows, figures.DashboardQuery(), NOW, 2, True)
    if not rows[-1].is_test:
        raise AssertionError("the row must be a test booking")
    assert (listed.total, listed.cards.all_bookings, listed.cards.test_bookings) == (2, 1, 1)
    assert (counted.business.total_bookings, counted.test_bookings) == (1, 1)
    assert figures.build_counted_summary(real, figures.DashboardQuery(), NOW, 2, True).test_bookings is None
