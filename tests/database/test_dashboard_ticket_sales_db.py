"""Issue 320: Ticket Sale Entries count on the Admin Dashboard and in Finance > Reports, like bookings, and nothing twice."""

from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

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
