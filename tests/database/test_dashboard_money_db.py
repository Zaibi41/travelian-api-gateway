"""gateway#86: the Dashboard's Money and balances cards."""

from datetime import datetime, timedelta, timezone

import sqlalchemy as sa

from app.core.field_visibility import require_finance
from app.db import finance_ops as ops, supplier_ledger as ledger
from app.main import app
from tests.database.test_finance_ops_db import FIN, RS, finance_user, sale, save  # noqa: F401 - fixture
from tests.database.test_ticket_sale_purchase_db import group

NOW = datetime.now(timezone.utc)
URL = "/v1/admin/dashboard/money-and-balances"


def cards(cost: bool = True) -> dict:
    from app.api.routes.admin_dashboard import _money_and_balances

    return _money_and_balances(cost).model_dump(exclude_none=True)


def test_cards_without_data_are_left_out(database):
    assert cards() == {}


def test_counts_low_balances_paid_not_issued_and_open_supplier_refunds(database):
    connection = database[0]
    ledger.set_opening(FIN, "airsial", 500_000 * RS, NOW - timedelta(days=2))
    connection.execute(sa.text("UPDATE suppliers SET low_threshold_minor = :t WHERE id = 'airsial'"), {"t": 1 * RS})
    assert cards() == {"low_balance_accounts": 0}  # a real zero

    ops.create_sale(FIN, sale(), finance_role=True)  # issued: paid and nothing to wait for
    assert cards()["supplier_payments_awaiting_confirmation"] == 0
    ops.create_sale(FIN, group(), finance_role=True)  # paid, awaiting the final PNR
    connection.execute(sa.text("UPDATE suppliers SET low_threshold_minor = :t WHERE id = 'airsial'"), {"t": 900_000 * RS})
    refund = ops.open_refund(FIN, supplier_id="airsial", booking_reference=None, reference=None, amount_minor=5_000 * RS,
                             reason="Schedule change", opened_on=None)
    assert cards() == {"low_balance_accounts": 1, "supplier_payments_awaiting_confirmation": 1, "refunds_awaiting_airline": 1}
    # Supplier balances need the cost and margin permission: that card is not sent.
    assert cards(cost=False) == {"supplier_payments_awaiting_confirmation": 1, "refunds_awaiting_airline": 1}

    ops.move_refund(FIN, refund.id, "received", None)
    assert cards()["refunds_awaiting_airline"] == 0


def test_a_settled_booking_waits_until_it_is_ticketed(database):
    connection, metadata = database[0], database[1]
    ledger.set_opening(FIN, "airsial", 100_000 * RS, NOW - timedelta(days=2))
    reference = save(connection, metadata, pnr="AAA111")
    ops.set_billable(FIN, reference, billable_minor=30_000 * RS, supplier_id="airsial", note=None)
    assert "supplier_payments_awaiting_confirmation" not in cards()  # nothing paid to a supplier yet
    ops.settle(FIN, reference, method="fresh", refund_id=None)
    assert cards()["supplier_payments_awaiting_confirmation"] == 1
    connection.execute(sa.text("UPDATE bookings SET booking_status = 'ticket_issued' WHERE reference = :r"), {"r": reference})
    assert cards()["supplier_payments_awaiting_confirmation"] == 0


def test_needs_the_finance_permission():
    from app.api.routes.admin_dashboard import router

    assert URL in app.openapi()["paths"]
    route = next(r for r in router.routes if r.path == "/admin/dashboard/money-and-balances")
    assert require_finance in [d.call for d in route.dependant.dependencies]
