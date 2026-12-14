"""Issue 314: Total for PNR. One total cost and sale price for a multi-passenger PNR, split equally by the gateway."""

from datetime import datetime, timedelta, timezone

from app.api.routes.finance_ops import SaleRequest, _sale_view
from app.db import finance_ops as ops, payment_accounts
from tests.database.test_finance_ops_db import FIN, RS, finance_user  # noqa: F401 - fixture

NOW = datetime.now(timezone.utc)


def request(**overrides) -> SaleRequest:
    values = dict(channel="direct", passenger_name="Muhammad Azam", route="LHE-MCT", pnr="9YCGCD", supplier_id=None,
                  amounts="total", cost_minor=155_000 * RS, sale_minor=160_000 * RS, ticket_status="issued",
                  booked_at=NOW - timedelta(minutes=5), issued_at=NOW - timedelta(minutes=1),
                  passengers=[{"name": "Muhammad Azam", "cost_minor": 0, "sale_minor": 0}, {"name": "Ayesha Azam", "cost_minor": 0, "sale_minor": 0},
                              {"name": "Ali Azam", "cost_minor": 0, "sale_minor": 0}])
    return SaleRequest(**{**values, **overrides})


def test_split_adds_up_exactly_with_the_rest_on_passenger_one():
    assert ops.split_total(155_000 * RS, 3) == [51_668 * RS, 51_666 * RS, 51_666 * RS]
    assert ops.split_total(160_000 * RS, 3) == [53_334 * RS, 53_333 * RS, 53_333 * RS]
    assert ops.split_total(100_050, 2) == [50_050, 50_000]  # paisa stay on Passenger 1
    assert sum(ops.split_total(155_000 * RS, 7)) == 155_000 * RS


def test_a_three_passenger_pnr_saves_with_only_the_two_totals(database):
    account = payment_accounts.add("bank_transfer", "UBL").id
    entry = ops.create_sale(FIN, request(received_minor=145_000 * RS, payment_account_id=account).to_input(), finance_role=True)
    assert (entry.cost_minor, entry.sale_minor) == (155_000 * RS, 160_000 * RS)
    assert sum(p.cost_minor for p in entry.passengers) == 155_000 * RS and sum(p.sale_minor for p in entry.passengers) == 160_000 * RS
    assert entry.profit_minor == 5_000 * RS and entry.due_minor == 15_000 * RS
    assert [d.due_minor for d in ops.customer_dues() if d.kind == "ticket_sale"] == [15_000 * RS]
    view = _sale_view(entry)
    assert view.amounts == "total" and [p.cost.amount_minor for p in view.passengers] == [51_668 * RS, 51_666 * RS, 51_666 * RS]


def test_per_passenger_still_takes_different_fares(database):
    per = request(amounts="per_passenger", cost_minor=0, sale_minor=0, passengers=[
        {"name": "Muhammad Azam", "cost_minor": 60_000 * RS, "sale_minor": 62_000 * RS},
        {"name": "Ali Azam", "cost_minor": 40_000 * RS, "sale_minor": 41_000 * RS}])
    entry = ops.create_sale(FIN, per.to_input(), finance_role=True)
    assert (entry.cost_minor, entry.sale_minor) == (100_000 * RS, 103_000 * RS)
    assert _sale_view(entry).amounts == "per_passenger"
