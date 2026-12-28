"""travelian#496: the pending ticket report against PostgreSQL: on hold, no supplier charge, unpaid; read only."""

import asyncio
from datetime import timedelta

import sqlalchemy as sa

from app.api.routes import finance_ops as routes
from app.core.field_visibility import ALL, NONE, BackOfficeUser
from app.db import finance_ops as ops, payment_accounts
from tests.database.test_finance_ops_db import FIN, NOW, RS, finance_user, sale  # noqa: F401 - fixtures
from tests.database.test_flight_payments_db import website_hold  # noqa: F401 - fixtures


def flags(reference: str) -> tuple[bool, bool, int] | None:
    found = next((i for i in ops.pending_tickets(NOW) if i.reference == reference), None)
    return None if found is None else (found.on_hold, found.no_supplier_charge, found.due_minor)


def account() -> str:
    return payment_accounts.add("bank_transfer", "UBL Business").id


def flags_at(reference: str, now):
    return next((i for i in ops.pending_tickets(now) if i.reference == reference), None)


def test_ticket_sales_are_listed_for_hold_and_unpaid_but_not_when_paid(database):
    held = f"TSE-{ops.create_sale(FIN, sale(ticket_status='on_hold', issued_at=None), finance_role=True).number}"
    unpaid = f"TSE-{ops.create_sale(FIN, sale(supplier_id=None, received_minor=0), finance_role=True).number}"
    waiting = f"TSE-{ops.create_sale(FIN, sale(supplier_id='airsial'), finance_role=False).number}"
    assert flags(held) == (True, False, 62_000 * RS)
    assert flags(unpaid) == (False, False, 62_000 * RS)
    assert flags(waiting) == (False, True, 62_000 * RS)
    assert next(i for i in ops.pending_tickets(NOW) if i.reference == held).hold_until is not None


def test_holds_and_tickets_without_a_supplier_charge(database, website_hold):  # noqa: F811
    connection, reference = website_hold
    on_hold, no_charge, due = flags(reference)
    assert on_hold and not no_charge and due > 0
    assert flags_at(reference, NOW + timedelta(days=30)) is None  # a lapsed hold holds nothing
    connection.execute(sa.text("UPDATE bookings SET booking_status = 'ticket_issued' WHERE reference = :r"), {"r": reference})
    assert flags(reference) == (False, True, due)


def test_supplier_charge_check_needs_the_cost_and_margin_permission(database):
    waiting = f"TSE-{ops.create_sale(FIN, sale(supplier_id='airsial', received_minor=0), finance_role=False).number}"
    paid_but_waiting = f"TSE-{ops.create_sale(FIN, sale(supplier_id='airsial', pnr='ZZZ999', received_minor=62_000 * RS, payment_account_id=account()), finance_role=False).number}"
    full = asyncio.run(routes.pending_tickets(BackOfficeUser(FIN.user_id, "super_admin", ALL)))
    staff = asyncio.run(routes.pending_tickets(BackOfficeUser(FIN.user_id, "staff", NONE, frozenset({"finance"}))))
    assert {waiting, paid_but_waiting} <= {i.reference for i in full.items}
    assert next(i for i in full.items if i.reference == waiting).no_supplier_charge is True
    assert paid_but_waiting not in {i.reference for i in staff.items}
    assert all(i.no_supplier_charge is None for i in staff.items)
