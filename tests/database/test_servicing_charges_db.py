"""travelian#495: an airline's reissue, void and penalty charges are their own entries: added on top of the ticket's cost,
never changing the sale, and not mistaken for the ticket's own supplier charge."""

import pytest
import sqlalchemy as sa

from app.db import finance, issuance as issuance_store, reconciliation
from app.services import finance_reports
from app.services.finance_profit import ProfitInputs, calculate
from tests.database.test_finance_ops_db import FIN, RS, finance_user  # noqa: F401 - fixtures
from tests.database.test_flight_payments_db import website_hold  # noqa: F401 - fixtures


def test_charges_are_added_on_top_of_whatever_the_ticket_cost():
    base = dict(selling_minor=1000, stored_cost_minor=800, cost_known=True, servicing_minor=[50, -10])
    quoted = calculate(ProfitInputs(**base))
    assert (quoted.supplier_charge_minor, quoted.supplier_charge_basis, quoted.servicing_minor, quoted.profit_minor) == (840, "quoted", 40, 160)
    recorded = calculate(ProfitInputs(**base, supplier_charges_minor=[810]))
    assert (recorded.supplier_charge_minor, recorded.profit_minor) == (850, 150)
    billable = calculate(ProfitInputs(**base, supplier_charges_minor=[810], billable_minor=820))
    assert (billable.supplier_charge_minor, billable.profit_minor) == (860, 140)
    assert calculate(ProfitInputs(selling_minor=1000, stored_cost_minor=None, cost_known=False, servicing_minor=[50])).profit_minor is None


def test_a_penalty_is_its_own_entry_and_the_sale_is_unchanged(database, website_hold):  # noqa: F811
    connection, reference = website_hold
    before = finance.booking_finance(reference)
    charge = finance.add_supplier_charge(reference, FIN, amount_minor=5_000 * RS, reason="Airline no-show penalty", charge_type="penalty")
    after = finance.booking_finance(reference)
    assert charge.source == "penalty" and after.booking.total_minor == before.booking.total_minor
    assert after.payments == before.payments
    profit = finance_reports.load_extras([reference])[reference]
    assert profit.servicing == [5_000 * RS] and profit.charges == []
    with pytest.raises(finance.FinanceRefused):
        finance.add_supplier_charge(reference, FIN, amount_minor=-6_000 * RS, reason="too much", charge_type="penalty")
    with pytest.raises(finance.FinanceRefused):
        finance.add_supplier_charge(reference, FIN, amount_minor=-1 * RS, reason="no void charge yet", charge_type="void")
    finance.add_supplier_charge(reference, FIN, amount_minor=-5_000 * RS, reason="Penalty entered twice", charge_type="penalty")


def test_a_penalty_does_not_stand_in_for_the_tickets_own_charge(database, website_hold):  # noqa: F811
    connection, reference = website_hold
    connection.execute(sa.text("UPDATE bookings SET booking_status = 'ticket_issued', cost_known = false WHERE reference = :r"), {"r": reference})
    finance.add_supplier_charge(reference, FIN, amount_minor=900 * RS, reason="Reissue fee", charge_type="reissue")
    assert not issuance_store.cost_known(reference)
    reconciliation.check_supplier_charges(FIN)
    kinds = [r["kind"] for r in reconciliation.list_mismatches()[0] if r["booking_reference"] == reference]
    assert kinds == ["ticket_without_charge"]
