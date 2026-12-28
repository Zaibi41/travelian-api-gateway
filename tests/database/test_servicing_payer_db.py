"""travelian#495: whoever the ticket was issued for pays a reissue, void or penalty charge: an agency from its wallet, a
customer in Customer Dues, otherwise Travelian. Needs migration 0074."""

from datetime import datetime, timezone

import pytest
import sqlalchemy as sa

from app.db import agency_wallets, booking_payments, finance, finance_ops as ops, finance_payments, payment_accounts, servicing
from app.services import finance_reports
from tests.database.test_booking_people import ACTOR
from tests.database.test_finance_ops_db import FIN, RS, balance, finance_user, refused_code, sale  # noqa: F401 - fixtures
from tests.database.test_flight_payments_db import TOTAL, website_hold  # noqa: F401 - fixtures

pytestmark = pytest.mark.real_notifications


@pytest.fixture(autouse=True)
def migrated(database):
    if not database[0].scalar(sa.text("SELECT to_regclass('servicing_charges') IS NOT NULL")):
        pytest.skip("migration 0074 is not in this checkout yet")


def agency(connection, *, wallet_rupees: int = 0) -> str:
    connection.execute(sa.text("INSERT INTO agencies (id, name, status) VALUES ('ag-495', 'Karachi Travels', 'active')"))
    if wallet_rupees:
        agency_wallets.add_entry(FIN, "ag-495", kind="adjustment", amount_minor=wallet_rupees * RS, reference=None, reason="Opening",
                                 occurred_at=datetime.now(timezone.utc), account_id=None)
    return "ag-495"


def wallet_rupees() -> int:
    return agency_wallets.statement("ag-495")[0].balance_minor // RS


def due(reference: str) -> int:
    return sum(d.due_minor for d in ops.customer_dues() if d.reference == reference) // RS


def charge(reference: str, rupees: int, kind: str = "penalty"):
    return finance.add_supplier_charge(reference, FIN, amount_minor=rupees * RS, reason="Secret supplier note", charge_type=kind)


def test_a_customers_charge_is_added_to_what_they_owe_and_can_be_corrected(database, website_hold):  # noqa: F811
    connection, reference = website_hold
    fare_due = due(reference)
    profit = finance_reports.load_extras([reference])[reference]
    assert not profit.recharged_minor
    charge(reference, 500)
    assert due(reference) == fare_due + 500
    assert finance_reports.load_extras([reference])[reference].recharged_minor == 500 * RS
    charge(reference, -200)
    assert due(reference) == fare_due + 300


def test_a_cancelled_booking_still_owes_the_penalty_and_can_be_paid_it(database, website_hold):  # noqa: F811
    connection, reference = website_hold
    account = payment_accounts.add("bank_transfer", "UBL 495")

    def pay(minor: int, payer_reference: str):
        booking_payments.record(reference, amount_minor=minor, currency="PKR", method="bank_transfer", account_id=account.id,
                                payer_reference=payer_reference, received_at=datetime.now(timezone.utc), actor_user_id=ACTOR)

    pay(TOTAL, "FARE")
    connection.execute(sa.text("UPDATE bookings SET booking_status = 'cancelled' WHERE reference = :r"), {"r": reference})
    charge(reference, 100, "void")
    assert due(reference) == 0  # the money we still hold covers it, and only the rest is due back to them
    assert [r["refundable_minor"] for r in finance_payments.refunds_due() if r["booking_reference"] == reference] == [TOTAL - 100 * RS]
    refund = finance.request_refund(reference, FIN, amount_minor=TOTAL, method="bank_transfer", reason="Cancelled")
    finance.approve_refund(refund.id, FIN)
    finance.mark_refund_paid(refund.id, FIN, payout_reference="BANK-1", paid_at=datetime.now(timezone.utc))
    assert due(reference) == 100
    with pytest.raises(booking_payments.PaymentRefused):
        pay(101 * RS, "TOO-MUCH")
    pay(100 * RS, "PENALTY")
    assert due(reference) == 0


def test_an_agencys_charge_comes_out_of_its_wallet_and_goes_back_when_corrected(database, website_hold):  # noqa: F811
    connection, reference = website_hold
    agency_id = agency(connection, wallet_rupees=2_000)
    connection.execute(sa.text("UPDATE bookings SET agency_id = :a WHERE reference = :r"), {"a": agency_id, "r": reference})
    before = due(reference)
    charge(reference, 600)
    assert wallet_rupees() == 1_400 and due(reference) == before
    assert refused_code(charge, reference, 1_000, "reissue") == "insufficient_wallet"
    assert wallet_rupees() == 1_400 and finance.booking_finance(reference).charges[-1].amount_minor == 600 * RS  # nothing saved
    charge(reference, -600)
    assert wallet_rupees() == 2_000
    entry = agency_wallets.agency_statement(agency_id)[1][-1]
    assert entry.reason == f"Penalty charge returned: booking {reference}" and "Secret" not in entry.reason


def test_a_charge_recorded_before_anyone_was_charged_is_not_returned_to_anyone(database, website_hold):  # noqa: F811
    connection, reference = website_hold
    connection.execute(sa.text("UPDATE bookings SET agency_id = :a WHERE reference = :r"), {"a": agency(connection, wallet_rupees=10), "r": reference})
    connection.execute(sa.text(
        "INSERT INTO supplier_charges (id, booking_id, amount_minor, currency, source, reason, recorded_by_user_id)"
        " SELECT 'old-495', id, :a, 'PKR', 'penalty', 'before', :u FROM bookings WHERE reference = :r"),
        {"a": 500 * RS, "u": ACTOR, "r": reference})
    charge(reference, -500)
    assert wallet_rupees() == 10


def test_without_an_agency_or_customer_travelian_pays(database, website_hold):  # noqa: F811
    connection, reference = website_hold
    connection.execute(sa.text("DELETE FROM booking_customers WHERE booking_id = (SELECT id FROM bookings WHERE reference = :r)"), {"r": reference})
    before = due(reference)
    charge(reference, 500)
    assert due(reference) == before and finance_reports.load_extras([reference])[reference].recharged_minor == 0


def entry_charge(entry_id: str, rupees: int, kind: str = "reissue") -> None:
    servicing.add_entry_charge(entry_id, FIN, charge_type=kind, amount_minor=rupees * RS, reason="Airline fee")


def test_a_customers_ticket_sale_charge_is_due_leaves_profit_alone_and_follows_a_correction(database):
    entry = ops.create_sale(FIN, sale(supplier_id=None, received_minor=0), finance_role=True)
    entry_charge(entry.id, 700)
    after = ops.sale_with_history(entry.number)[0]
    assert (after.due_minor, after.profit_minor, after.sale_minor) == (62_700 * RS, 2_000 * RS, 62_000 * RS)
    assert due(f"TSE-{entry.number}") == 62_700
    account = payment_accounts.add("bank_transfer", "UBL TSE")
    corrected = ops.correct_sale(FIN, entry.id, sale(supplier_id=None, received_minor=62_700 * RS, payment_account_id=account.id), "Paid")
    assert corrected.id != entry.id and corrected.due_minor == 0 and due(f"TSE-{corrected.number}") == 0
    entry_charge(corrected.id, -700)
    assert ops.delete_sale(FIN, corrected.id, "wrong").state == "deleted"
    assert due(f"TSE-{corrected.number}") == 0


def test_an_agencys_ticket_sale_charge_uses_its_wallet_and_the_suppliers_balance(database):
    connection = database[0]
    agency_id = agency(connection, wallet_rupees=1_000)
    from app.db import supplier_ledger as ledger
    ledger.set_opening(FIN, "airsial", 100_000 * RS, datetime(2026, 1, 1, tzinfo=timezone.utc))
    entry = ops.create_sale(FIN, sale(channel="b2b", agency_id=agency_id), finance_role=True)
    assert balance("airsial") == 40_000 * RS
    entry_charge(entry.id, 700)
    assert wallet_rupees() == 300 and balance("airsial") == 39_300 * RS
    assert any(i.description == f"Ticket Sale Entry #{entry.number}: reissue charge" for i in ledger.ledger("airsial")[2])
    assert refused_code(entry_charge, entry.id, 400) == "insufficient_wallet"
    assert balance("airsial") == 39_300 * RS
    # It can't move to another payer while the agency holds the charge.
    assert "Reverse those charges" in " ".join(ops.preview_correction(entry.id, sale(channel="direct"), FIN).problems)
    entry_charge(entry.id, -700)
    assert wallet_rupees() == 1_000 and balance("airsial") == 40_000 * RS
    assert ops.sales_profit(None, None)[0] == 2_000 * RS


def test_an_entry_on_hold_takes_no_charge(database):
    entry = ops.create_sale(FIN, sale(supplier_id=None, ticket_status="on_hold"), finance_role=True)
    assert refused_code(entry_charge, entry.id, 100) == "not_chargeable"


def test_a_charge_never_takes_money_set_aside_for_a_held_booking(database, website_hold):  # noqa: F811
    connection, reference = website_hold  # a running, unpaid hold of TOTAL
    agency_id = agency(connection)
    agency_wallets.add_entry(FIN, agency_id, kind="adjustment", amount_minor=TOTAL + 500 * RS, reference=None, reason="Opening",
                             occurred_at=datetime.now(timezone.utc), account_id=None)
    connection.execute(sa.text("UPDATE bookings SET agency_id = :a WHERE reference = :r"), {"a": agency_id, "r": reference})
    assert refused_code(charge, reference, 501) == "insufficient_wallet"
    assert "set aside" in servicing.booking_payer_info(
        connection.scalar(sa.text("SELECT id FROM bookings WHERE reference = :r"), {"r": reference})).note
    charge(reference, 500)
    assert agency_wallets.statement(agency_id)[0].balance_minor == TOTAL


def bank_of(account_id: str):
    return next(a for a in ops.account_balances() if a.id == account_id)


def test_a_charge_on_an_unpaid_ticket_is_owed_until_the_bank_transfer_is_recorded(database):
    from app.db import supplier_ledger as ledger
    ledger.set_opening(FIN, "sooperfare", 1_000 * RS, datetime(2026, 1, 1, tzinfo=timezone.utc))
    account = payment_accounts.add("bank_transfer", "UBL Fees")
    entry = ops.create_sale(FIN, sale(supplier_id="sooperfare", supplier_payment="unpaid"), finance_role=True)
    entry_charge(entry.id, 5_000)  # above the prepaid balance: it isn't paid from it, so D52 doesn't apply
    assert balance("sooperfare") == 1_000 * RS
    assert [(p.charges, p.amount_minor) for p in ops.supplier_payables()] == [(False, 60_000 * RS), (True, 5_000 * RS)]
    assert bank_of(account.id).supplier_payments_minor == 0
    assert servicing.entry_servicing(entry.id, supplier_names=True).owed_minor == 5_000 * RS
    entry_charge(entry.id, -1_000)  # a correction before the transfer lowers what is owed
    corrected = ops.correct_sale(FIN, entry.id, sale(supplier_id="sooperfare", supplier_payment="unpaid", received_minor=1 * RS,
                                                     payment_account_id=account.id), "Paid a rupee")
    owed = [p for p in ops.supplier_payables() if p.charges]
    assert [(p.sale_id, p.amount_minor) for p in owed] == [(corrected.id, 4_000 * RS)]
    servicing.mark_charges_paid(FIN, corrected.id, supplier_id="sooperfare", account_id=account.id, reference="FT-9")
    assert not [p for p in ops.supplier_payables() if p.charges]
    assert bank_of(account.id).supplier_payments_minor == 4_000 * RS and balance("sooperfare") == 1_000 * RS
    assert refused_code(servicing.mark_charges_paid, FIN, corrected.id, supplier_id="sooperfare", account_id=account.id,
                        reference="FT-10") == "not_unpaid"


def test_a_charge_already_transferred_is_recorded_against_that_account(database):
    account = payment_accounts.add("bank_transfer", "UBL Fees")
    paid = ops.create_sale(FIN, sale(supplier_id="sooperfare", supplier_payment="bank_transfer", supplier_paid_account_id=account.id,
                                     supplier_paid_reference="FT-1"), finance_role=True)

    def add(rupees: int, **bank):
        servicing.add_entry_charge(paid.id, FIN, charge_type="penalty", amount_minor=rupees * RS, reason="Airline fee", **bank)

    assert refused_code(add, 500, paid_account_id=account.id) == "reference_required"
    add(500, paid_account_id=account.id, paid_reference="FT-2")
    assert bank_of(account.id).supplier_payments_minor == 60_500 * RS and not ops.supplier_payables()
    assert refused_code(add, -500, paid_account_id=account.id, paid_reference="FT-3") == "no_transfer"
    add(-500)  # the charge is reversed; the transfer that happened stays on the account
    assert bank_of(account.id).supplier_payments_minor == 60_500 * RS and not ops.supplier_payables()
    from_balance = ops.create_sale(FIN, sale(supplier_id=None), finance_role=True)
    assert refused_code(servicing.add_entry_charge, from_balance.id, FIN, charge_type="void", amount_minor=RS, reason="x",
                        paid_account_id=account.id, paid_reference="FT-4") == "no_transfer"


def test_voiding_keeps_a_customers_fee_charged_and_visible(database):
    entry = ops.create_sale(FIN, sale(supplier_id=None, received_minor=0), finance_role=True)
    entry_charge(entry.id, 700, "void")
    voided = ops.delete_sale(FIN, entry.id, "Ticket voided")
    assert (voided.state, voided.due_minor) == ("deleted", 700 * RS)
    assert due(f"TSE-{entry.number}") == 700
    info = servicing.entry_servicing(entry.id, supplier_names=True)
    assert [c.amount_minor for c in info.charges] == [700 * RS] and not info.can_record and info.can_correct
    assert refused_code(entry_charge, entry.id, 100) == "not_chargeable"
    assert ops.sales_profit(None, None) == (0, 0)


def test_voiding_keeps_an_agencys_fee_in_its_wallet_and_the_supplier_records(database):
    connection = database[0]
    agency_id = agency(connection, wallet_rupees=1_000)
    from app.db import supplier_ledger as ledger
    ledger.set_opening(FIN, "sooperfare", 100_000 * RS, datetime(2026, 1, 1, tzinfo=timezone.utc))
    entry = ops.create_sale(FIN, sale(channel="b2b", agency_id=agency_id, supplier_id="sooperfare"), finance_role=True)
    entry_charge(entry.id, 700, "void")
    ops.delete_sale(FIN, entry.id, "Ticket voided")
    assert wallet_rupees() == 300 and balance("sooperfare") == 99_300 * RS  # the cost is given back, the fee stays
    unpaid = ops.create_sale(FIN, sale(supplier_id="sooperfare", supplier_payment="unpaid"), finance_role=True)
    entry_charge(unpaid.id, 50, "void")
    ops.delete_sale(FIN, unpaid.id, "Ticket voided")
    assert [(p.charges, p.amount_minor) for p in ops.supplier_payables()] == [(True, 50 * RS)]
    account = payment_accounts.add("bank_transfer", "UBL Fees")
    servicing.mark_charges_paid(FIN, unpaid.id, supplier_id="sooperfare", account_id=account.id, reference="FT-7")
    assert bank_of(account.id).supplier_payments_minor == 50 * RS and not ops.supplier_payables()


def test_voiding_keeps_travelians_own_cost_of_the_fee(database):
    entry = ops.create_sale(FIN, sale(supplier_id=None), finance_role=True)
    database[0].execute(sa.text(
        "INSERT INTO servicing_charges (id, ticket_sale_id, charge_type, amount_minor, payer, passed_on_minor, reason)"
        " VALUES ('borne-495', :t, 'void', :a, 'travelian', 0, 'fee')"), {"t": entry.id, "a": 90 * RS})
    ops.delete_sale(FIN, entry.id, "Ticket voided")
    assert ops.sales_profit(None, None) == (-90 * RS, 0)


def voided_with_fee(rupees: int, **overrides):
    entry = ops.create_sale(FIN, sale(supplier_id=None, received_minor=0, **overrides), finance_role=True)
    entry_charge(entry.id, rupees, "void")
    ops.delete_sale(FIN, entry.id, "Ticket voided")
    return entry


def test_a_customers_payment_of_a_voided_entrys_fee_is_recorded_into_the_account(database):
    if not database[0].scalar(sa.text("SELECT to_regclass('servicing_receipts') IS NOT NULL")):
        pytest.skip("migration 0078 is not in this checkout yet")
    account = payment_accounts.add("bank_transfer", "UBL Fees")
    entry = voided_with_fee(700)

    def pay(rupees: int, account_id: str = account.id, sale_id: str = entry.id):
        servicing.record_fee_payment(FIN, sale_id, amount_minor=rupees * RS, account_id=account_id)

    assert refused_code(pay, 701) == "amount_too_high"
    assert refused_code(pay, 100, "nope") == "invalid_account"
    live = ops.create_sale(FIN, sale(supplier_id=None), finance_role=True)
    assert refused_code(pay, 1, sale_id=live.id) == "not_voided"
    pay(200)
    after = ops.sale_with_history(entry.number)[0]
    assert (after.state, after.due_minor, after.fee_received_minor, due(f"TSE-{entry.number}")) == ("deleted", 500 * RS, 200 * RS, 500)
    assert bank_of(account.id).ticket_sale_receipts_minor == 200 * RS
    pay(500)
    assert due(f"TSE-{entry.number}") == 0 and refused_code(pay, 1) == "nothing_due"
    entry_charge(entry.id, -700, "void")  # reversed after it was paid: the money stays on the account, nothing is due
    assert ops.sale_with_history(entry.number)[0].due_minor == 0 and bank_of(account.id).ticket_sale_receipts_minor == 700 * RS


def test_a_wrong_fee_on_a_voided_entry_can_be_reversed(database):
    connection = database[0]
    agency_id = agency(connection, wallet_rupees=1_000)
    entry = voided_with_fee(700, channel="b2b", agency_id=agency_id)
    assert wallet_rupees() == 300
    assert refused_code(entry_charge, entry.id, -800, "void") == "below_zero"
    assert refused_code(entry_charge, entry.id, -100, "penalty") == "below_zero"
    entry_charge(entry.id, -700, "void")
    assert wallet_rupees() == 1_000 and not servicing.entry_servicing(entry.id, supplier_names=True).can_correct
    customers = voided_with_fee(300)
    entry_charge(customers.id, -300, "void")
    assert due(f"TSE-{customers.number}") == 0


def test_reversing_a_transferred_fee_says_the_transfer_stays(database):
    account = payment_accounts.add("bank_transfer", "UBL Fees")
    entry = ops.create_sale(FIN, sale(supplier_id="sooperfare", supplier_payment="unpaid"), finance_role=True)
    entry_charge(entry.id, 500, "void")
    servicing.mark_charges_paid(FIN, entry.id, supplier_id="sooperfare", account_id=account.id, reference="FT-1")
    ops.delete_sale(FIN, entry.id, "Ticket voided")
    note = servicing.entry_servicing(entry.id, supplier_names=True).correction_note
    assert "Rs 500 already transferred to the supplier's bank stays on that account." in note
    entry_charge(entry.id, -500, "void")
    assert bank_of(account.id).supplier_payments_minor == 500 * RS and not ops.supplier_payables()
