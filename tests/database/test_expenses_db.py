"""Finance > Expenses (travelian#251, migration 0055)."""

from datetime import date, timedelta

import pytest

from app.db import expenses, finance_ops as ops, payment_accounts
from tests.database.test_finance_ops_db import FIN, RS, finance_user, refused_code  # noqa: F401 - fixture


def expense(account_id: str, **overrides) -> expenses.ExpenseInput:
    values = dict(spent_on=date.today() - timedelta(days=1), category="rent", amount_minor=50_000 * RS, payment_account_id=account_id,
                  note="  December office rent  ")
    return expenses.ExpenseInput(**{**values, **overrides})


def current(account_id: str) -> int:
    return next(a for a in ops.account_balances() if a.id == account_id).current_minor


def test_an_expense_comes_out_of_the_account_and_a_void_puts_it_back(database):
    bank = payment_accounts.add("bank_transfer", "Meezan Business").id
    saved = expenses.create(FIN, expense(bank))
    assert (saved.number, saved.category, saved.note, saved.payment_account, saved.state) == (saved.number, "rent", "December office rent", "Meezan Business", "active")
    account = next(a for a in ops.account_balances() if a.id == bank)
    assert account.expenses_minor == 50_000 * RS and account.current_minor == -50_000 * RS
    assert [e.id for e in expenses.list_expenses()] == [saved.id]
    voided = expenses.void(FIN, saved.id, "Entered twice")
    assert voided.state == "voided" and voided.void_reason == "Entered twice"
    assert current(bank) == 0
    assert expenses.list_expenses() == [] and [e.id for e in expenses.list_expenses(state="voided")] == [saved.id]
    assert refused_code(expenses.void, FIN, saved.id, "again") == "voided"
    assert refused_code(expenses.update, FIN, saved.id, expense(bank), reason="x") == "voided"


def test_edit_in_place_with_a_reason(database):
    bank = payment_accounts.add("bank_transfer", "UBL").id
    other = payment_accounts.add("jazzcash", "JazzCash").id
    saved = expenses.create(FIN, expense(bank))
    assert refused_code(expenses.update, FIN, saved.id, expense(bank, amount_minor=40_000 * RS), reason=" ") == "reason_required"
    assert refused_code(expenses.update, FIN, saved.id, expense(bank), reason="no change") == "no_change"
    edited = expenses.update(FIN, saved.id, expense(other, amount_minor=40_000 * RS, category="utilities"), reason="Wrong account")
    assert (edited.id, edited.amount_minor, edited.category, edited.payment_account_id) == (saved.id, 40_000 * RS, "utilities", other)
    assert current(bank) == 0 and current(other) == -40_000 * RS


@pytest.mark.parametrize(("overrides", "code"), [
    ({"category": "travel"}, "invalid_category"),
    ({"amount_minor": 0}, "invalid_amount"),
    ({"spent_on": date.today() + timedelta(days=2)}, "future_date"),
    ({"payment_account_id": "missing"}, "invalid_account"),
])
def test_what_is_refused(database, overrides, code):
    bank = payment_accounts.add("bank_transfer", "UBL").id
    assert refused_code(expenses.create, FIN, expense(bank, **overrides)) == code


def test_a_receipt_only_from_the_user_who_uploaded_it(database):
    bank = payment_accounts.add("bank_transfer", "UBL").id
    key = "payment-proof/expenses/00000000-0000-4000-8000-000000000001.pdf"
    assert refused_code(expenses.create, FIN, expense(bank, receipt_key=key)) == "invalid_receipt"
    expenses.record_upload(key, FIN.user_id)
    saved = expenses.create(FIN, expense(bank, receipt_key=key))
    assert saved.has_receipt and expenses.receipt_key(saved.id) == key
    assert refused_code(expenses.create, FIN, expense(bank, receipt_key=key)) == "invalid_receipt"  # already attached
