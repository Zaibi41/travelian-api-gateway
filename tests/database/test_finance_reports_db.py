"""Reports with a database (travelian#70): the report, the booking's Fare profit and the dashboard tile agree."""

from datetime import datetime, timezone

from sqlalchemy import text

from app.core.field_visibility import ALL, BackOfficeUser
from app.api.routes.finance import build_report
from app.db import booking_people, finance
from app.db import bookings as store
from app.services import admin_bookings, admin_dashboard, finance_reports
from app.services.admin_dashboard import DashboardQuery
from tests.database.test_finance_foundations import WHO, fresh, pay

ADMIN = BackOfficeUser("11111111-1111-4111-8111-111111111111", "super_admin", ALL)


def test_report_booking_and_dashboard_use_the_same_profit(database):
    connection, metadata, _ = database
    reference = fresh(connection, metadata)            # selling 46,700 / cost 45,770
    payment = pay(reference, 46_700)
    finance.add_payment_fee(payment.id, WHO, amount_minor=300, reason="Bank charge")
    finance.add_supplier_charge(reference, WHO, amount_minor=45_000, reason="Portal")
    old = fresh(connection, metadata, pnr="OLD999", supplier_total_minor=46_700)
    pay(old, 46_700, "TXN-OLD")
    connection.execute(text("UPDATE bookings SET cost_known = false WHERE reference = :r"), {"r": old})

    report = build_report(ADMIN, None, None, "day", None)
    assert report.totals.bookings == 2 and report.totals.profit_not_known == 1
    assert report.totals.profit.amount_minor == 46_700 - 45_000 - 300 == 1_400
    assert report.totals.sales.amount_minor == 93_400
    assert {m.method for m in report.payments_by_method} == {"bank_transfer"}
    assert [b.booking_reference for b in report.by_booking if b.profit is None] == [old]

    rows = {r.booking_id: r for r in store.list_dashboard_bookings()}
    detail = admin_bookings.build_detail(rows[reference], ALL, booking_people.read(reference))
    assert detail.fare.profit.profit.amount_minor == 1_400 and detail.fare.profit.supplier_charge_basis == "recorded"

    summary = admin_dashboard.build_summary(list(rows.values()), DashboardQuery(period="all"), datetime.now(timezone.utc), 24, True,
                                            profit_loader=finance_reports.profits)
    pkr = next(a for a in summary.business.gross_profit if a.currency == "PKR")
    assert (pkr.amount_minor, pkr.profit_not_known) == (1_400, 1)


def test_channel_agency_and_missing_cost_filters(database):
    connection, metadata, _ = database
    connection.execute(text("INSERT INTO agencies (id, name, status) VALUES ('a1', 'Al Haider', 'active'), ('a2', 'Sky', 'active')"))
    direct, first, second = fresh(connection, metadata), fresh(connection, metadata, pnr="AGN111"), fresh(connection, metadata, pnr="AGN222")
    for reference, agency in ((first, "a1"), (second, "a2")):
        connection.execute(text("UPDATE bookings SET agency_id = :a WHERE reference = :r"), {"a": agency, "r": reference})
    for number, reference in enumerate((direct, first, second)):
        pay(reference, 46_700, f"TXN-{number}")
        finance.add_supplier_charge(reference, WHO, amount_minor=45_000, reason="Portal")
    unknown = fresh(connection, metadata, pnr="OLD999", supplier_total_minor=46_700)
    pay(unknown, 46_700, "TXN-OLD")
    connection.execute(text("UPDATE bookings SET cost_known = false WHERE reference = :r"), {"r": unknown})

    def report(**kw):
        return build_report(ADMIN, None, None, "day", None, **kw)

    def references(r):
        return {b.booking_reference for b in r.by_booking}

    everything = report()
    assert [(a.id, a.name) for a in everything.agencies] == [("a1", "Al Haider"), ("a2", "Sky")]
    assert references(everything) == {direct, first, second, unknown}
    b2b, b2c, one = report(channel="b2b"), report(channel="b2c"), report(agency_id="a1")
    assert references(b2b) == {first, second} and references(b2c) == {direct, unknown} and references(one) == {first}
    assert report(channel="b2c", agency_id="a1").totals.bookings == 0
    assert sum(m.amount.amount_minor for m in one.payments_by_method) == 46_700
    assert sum(s.ticket_charges.amount_minor for s in b2b.supplier_spend) == 2 * 45_000
    assert len(one.agencies) == 2  # the filter keeps every choice
    missing = report(missing_cost=True)
    assert references(missing) == {unknown} and missing.totals.bookings == 4  # only the list is narrowed


def test_marking_issued_by_hand_needs_the_supplier_cost(database):
    from app.db import issuance

    connection, metadata, _ = database
    reference = fresh(connection, metadata)
    assert issuance.cost_known(reference) is True
    connection.execute(text("UPDATE bookings SET cost_known = false WHERE reference = :r"), {"r": reference})
    assert issuance.cost_known(reference) is False
    from app.db import finance_ops

    finance_ops.set_billable(WHO, reference, billable_minor=45_000, supplier_id=None, note=None)
    assert issuance.cost_known(reference) is True
    charged = fresh(connection, metadata, pnr="CHG111")
    connection.execute(text("UPDATE bookings SET cost_known = false WHERE reference = :r"), {"r": charged})
    finance.add_supplier_charge(charged, WHO, amount_minor=45_000, reason="Portal")
    assert issuance.cost_known(charged) is True
    assert issuance.cost_known("TRV-NOTHING") is False
