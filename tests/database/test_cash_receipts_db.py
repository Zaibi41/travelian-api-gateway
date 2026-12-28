"""Cash for the amount received (travelian#546): Travelian's Ticket Sale Entry and an agency's own books."""

import pytest
import sqlalchemy as sa

from app.api.routes import agency_books as books_routes
from app.db import agency_books as books, expenses, finance, finance_ops as ops, payment_accounts, supplier_ledger as ledger
from tests.database.test_agency_books_db import sale as agency_sale, two  # noqa: F401 - fixture
from tests.database.test_booking_people import ACTOR
from tests.database.test_finance_ops_db import FIN, RS, finance_user, sale  # noqa: F401 - fixture


@pytest.fixture
def cash(database):
    connection, _, _ = database
    first = payment_accounts.cash_account(connection, ACTOR)
    assert payment_accounts.cash_account(connection, ACTOR) == first  # never a second one
    return first[0]


def balances():
    return {a.id: a.current_minor for a in ops.account_balances()}


def travelian(**overrides):
    return sale(supplier_id=None, **overrides)


def test_cash_is_in_no_account_choice_but_has_its_own_balance(cash):
    bank = payment_accounts.add("bank_transfer", "UBL Travelian", bank_name="UBL", account_title="Travelian", account_number="1234567890")
    assert cash not in {a.id for a in payment_accounts.list_accounts()} | {a.id for a in payment_accounts.list_accounts(True)}
    with pytest.raises(payment_accounts.AccountError):
        payment_accounts.deactivate(cash)

    part = ops.create_sale(FIN, travelian(received_minor=20_000 * RS, payment_account_id=cash, cash_note="  Given by  Ali "), finance_role=True)
    assert (part.payment_account, part.cash_note, part.due_minor) == ("Cash", "Given by Ali", 42_000 * RS)
    full = ops.create_sale(FIN, travelian(received_minor=62_000 * RS, payment_account_id=cash), finance_role=True)
    assert full.cash_note is None and full.due_minor == 0
    assert balances()[cash] == 82_000 * RS and balances()[bank.id] == 0
    assert [(r.number, r.amount_minor, r.note) for r in ops.cash_receipts()] == [(full.number, 62_000 * RS, None),
                                                                                 (part.number, 20_000 * RS, "Given by Ali")]

    # A note only is changed in place; money changes reverse and save a corrected entry; a void takes the cash out.
    edited = ops.correct_sale(FIN, part.id, travelian(received_minor=20_000 * RS, payment_account_id=cash, cash_note="Given by Bilal"), "Note")
    assert edited.id == part.id and edited.cash_note == "Given by Bilal"
    moved = ops.correct_sale(FIN, part.id, travelian(received_minor=30_000 * RS, payment_account_id=bank.id, cash_note="stale"), "Paid by bank")
    assert moved.cash_note is None and balances()[cash] == 62_000 * RS and balances()[bank.id] == 30_000 * RS
    ops.delete_sale(FIN, full.id, "Entered twice")
    assert balances()[cash] == 0 and ops.cash_receipts() == []


def test_cash_cannot_pay_suppliers_or_expenses(cash):
    with pytest.raises(finance.FinanceRefused):
        ledger.add_top_up(FIN, "airsial", kind="top_up", amount_minor=RS, reference=None, reason=None, occurred_at=sale().booked_at,
                          paid_from_account_id=cash)
    problems = ops.preview_sale(sale(supplier_id="nct", supplier_payment="bank_transfer", supplier_paid_account_id=cash,
                                     supplier_paid_reference="x"), confirmed=True).problems
    assert "Choose the bank account the supplier was paid from." in problems
    with pytest.raises(finance.FinanceRefused):
        expenses.create(FIN, expenses.ExpenseInput(ops.today_pkt(), "rent", RS, cash, None, None))


def test_an_agency_without_a_cash_account_gets_one_once(two):
    a, b = two
    one = books.add_sale(a, ACTOR, agency_sale(), booking_reference=None, received_minor=10_000 * RS, account_id=books.CASH_CHOICE,
                         cash_note="Ali at the counter")
    books.receive(a, ACTOR, one, amount_minor=5_000 * RS, account_id=books.CASH_CHOICE, received_on=books.today(), note=None)
    [account] = books.accounts(a)
    assert (account["name"], account["kind"], account["balance_minor"]) == ("Cash", "cash", 15_000 * RS)
    row = books.sale(a, one)
    assert row["due_minor"] == 35_000 * RS and [r["note"] for r in row["cash_receipts"]] == ["Ali at the counter", None]
    assert books.accounts(b) == []
    books.void_sale(a, one, "Cancelled")
    assert books.accounts(a)[0]["balance_minor"] == 0


def test_an_existing_cash_account_is_used_and_a_bank_receipt_keeps_no_cash_note(two):
    a, _ = two
    drawer = books.add_account(a, ACTOR, kind="cash", name="Office cash", opening_balance_minor=0)
    bank = books.add_account(a, ACTOR, kind="bank", name="Cash", opening_balance_minor=0)  # a bank account with that name
    books.add_sale(a, ACTOR, agency_sale(), booking_reference=None, received_minor=RS, account_id=books.CASH_CHOICE)
    books.add_sale(a, ACTOR, agency_sale(), booking_reference=None, received_minor=RS, account_id=bank, cash_note="not cash")
    found = {x["id"]: x["balance_minor"] for x in books.accounts(a)}
    assert found == {drawer: RS, bank: RS}
    assert all(m["description"] is None for m in books.movements(a))


def test_only_someone_with_accounts_switches_a_cash_account_back_on(two):
    a, _ = two
    drawer = books.add_account(a, ACTOR, kind="cash", name="Office cash", opening_balance_minor=0)
    sale_id = books.add_sale(a, ACTOR, agency_sale(), booking_reference=None, received_minor=0, account_id=None)
    books.update_account(a, drawer, name="Office cash", opening_balance_minor=0, active=False)

    def pay(**kwargs):
        books.receive(a, ACTOR, sale_id, amount_minor=RS, account_id=books.CASH_CHOICE, received_on=books.today(), note=None, **kwargs)

    for attempt in (pay, lambda: books.add_sale(a, ACTOR, agency_sale(), booking_reference=None, received_minor=RS,
                                                account_id=books.CASH_CHOICE)):
        with pytest.raises(books.Refused) as error:
            attempt()
        assert (error.value.status, error.value.code) == (422, "cash_off")
    assert [(x["id"], x["active"], x["balance_minor"]) for x in books.accounts(a)] == [(drawer, False, 0)]
    assert len(books.sales(a)) == 1
    pay(may_switch_on_cash=True)
    assert [(x["id"], x["active"], x["balance_minor"]) for x in books.accounts(a)] == [(drawer, True, RS)]
