"""Finance > Expenses (travelian#251, migration 0055): operating costs paid from a Travelian payment account.

An active expense takes its amount off the account's balance on Accounts & Ledgers (finance_ops.account_balances). Super
Admin can edit one in place or void it with a reason (both audited); a voided expense no longer counts.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
from uuid import uuid4
from zoneinfo import ZoneInfo

from sqlalchemy import text

from app.db import agencies, finance

Refused = finance.FinanceRefused
PKT = ZoneInfo("Asia/Karachi")
CATEGORIES = ("salaries", "rent", "utilities", "software", "marketing", "legal", "other")
MAX_AMOUNT_MINOR = 100_000_000_000
UPLOAD_VALID = timedelta(days=1)


@dataclass
class ExpenseInput:
    spent_on: date
    category: str
    amount_minor: int
    payment_account_id: str
    note: str | None
    receipt_key: str | None = None


@dataclass
class Expense:
    id: str
    number: int
    spent_on: date
    category: str
    amount_minor: int
    payment_account_id: str
    payment_account: str | None
    payment_account_ownership: str | None
    note: str | None
    has_receipt: bool
    recorded_by_user_id: str | None
    recorded_by_name: str | None
    recorded_by_role: str | None
    recorded_at: datetime
    state: str
    void_reason: str | None
    voided_at: datetime | None


_SELECT = """SELECT e.*, a.label AS account_label, a.ownership AS account_ownership,
  coalesce(nullif(u.display_name, ''), u.email) AS recorder_name, r.name AS recorder_role
  FROM expenses e LEFT JOIN payment_accounts a ON a.id = e.payment_account_id LEFT JOIN users u ON u.id = e.recorded_by_user_id
  LEFT JOIN roles r ON r.id = u.role_id"""


def _expense(r) -> Expense:
    return Expense(r["id"], r["number"], r["spent_on"], r["category"], r["amount_minor"], r["payment_account_id"], r["account_label"],
                   r["account_ownership"], r["note"], bool(r["receipt_key"]), r["recorded_by_user_id"], r["recorder_name"], r["recorder_role"],
                   r["recorded_at"], r["state"], r["void_reason"], r["voided_at"])


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _check(connection, e: ExpenseInput, *, current_account: str | None = None) -> ExpenseInput:
    note = " ".join((e.note or "").split()) or None
    if e.category not in CATEGORIES:
        raise Refused(422, "Choose the category.", "invalid_category")
    if not 0 < e.amount_minor <= MAX_AMOUNT_MINOR:
        raise Refused(422, "Enter the amount in rupees.", "invalid_amount")
    if e.spent_on > _now().astimezone(PKT).date():
        raise Refused(422, "The date can't be in the future.", "future_date")
    active = connection.scalar(text("SELECT active FROM payment_accounts WHERE id = :a AND method <> 'cash'"), {"a": e.payment_account_id})
    # An expense being edited may keep an account that has since been deactivated.
    if active is None or (not active and e.payment_account_id != current_account):
        raise Refused(422, "Choose the account it was paid from.", "invalid_account")
    if note and len(note) > 500:
        raise Refused(422, "Keep the note to 500 characters.", "note_too_long")
    return ExpenseInput(e.spent_on, e.category, e.amount_minor, e.payment_account_id, note, e.receipt_key)


def _values(e: ExpenseInput) -> dict:
    return {"spent_on": e.spent_on.isoformat(), "category": e.category, "amount_minor": e.amount_minor,
            "payment_account_id": e.payment_account_id, "note": e.note}


def record_upload(asset_key: str, user_id: str) -> None:
    """A receipt upload link was signed for this user: only they may attach it (once)."""
    with agencies.application_engine().begin() as connection:
        connection.execute(text("INSERT INTO expense_receipt_uploads (asset_key, user_id) VALUES (:k, :u)"), {"k": asset_key, "u": user_id})


def _claim(connection, asset_key: str, user_id: str | None, expense_id: str) -> None:
    row = connection.execute(text("SELECT user_id, created_at, claimed_expense_id FROM expense_receipt_uploads WHERE asset_key = :k FOR UPDATE"),
                             {"k": asset_key}).mappings().one_or_none()
    if row is None or row["user_id"] != user_id or row["created_at"] < _now() - UPLOAD_VALID \
            or row["claimed_expense_id"] not in (None, expense_id):
        raise Refused(422, "Upload the receipt again, then save.", "invalid_receipt")
    connection.execute(text("UPDATE expense_receipt_uploads SET claimed_expense_id = :e WHERE asset_key = :k"), {"e": expense_id, "k": asset_key})


def _read(connection, expense_id: str) -> Expense:
    row = connection.execute(text(_SELECT + " WHERE e.id = :id"), {"id": expense_id}).mappings().one_or_none()
    if row is None:
        raise Refused(404, "Expense not found.", "not_found")
    return _expense(row)


def create(actor: finance.Actor, e: ExpenseInput) -> Expense:
    with agencies.application_engine().begin() as connection:
        e = _check(connection, e)
        expense_id = str(uuid4())
        connection.execute(text(
            "INSERT INTO expenses (id, spent_on, category, amount_minor, payment_account_id, note, recorded_by_user_id)"
            " VALUES (:id, :d, :c, :a, :acc, :n, :u)"),
            {"id": expense_id, "d": e.spent_on, "c": e.category, "a": e.amount_minor, "acc": e.payment_account_id, "n": e.note, "u": actor.user_id})
        if e.receipt_key:
            _claim(connection, e.receipt_key, actor.user_id, expense_id)
            connection.execute(text("UPDATE expenses SET receipt_key = :k WHERE id = :id"), {"k": e.receipt_key, "id": expense_id})
        finance.audit(connection, actor, "expense_recorded", "expense", expense_id, after={**_values(e), "receipt": bool(e.receipt_key)})
        return _read(connection, expense_id)


def update(actor: finance.Actor, expense_id: str, e: ExpenseInput, *, reason: str) -> Expense:
    """Edit in place (Super Admin; the route checks). The receipt is replaced only when a new one is given."""
    reason = " ".join((reason or "").split())
    if not reason:
        raise Refused(422, "Say why the expense is being changed.", "reason_required")
    with agencies.application_engine().begin() as connection:
        row = connection.execute(text("SELECT * FROM expenses WHERE id = :id FOR UPDATE"), {"id": expense_id}).mappings().one_or_none()
        if row is None:
            raise Refused(404, "Expense not found.", "not_found")
        if row["state"] != "active":
            raise Refused(409, "A voided expense can't be changed.", "voided")
        e = _check(connection, e, current_account=row["payment_account_id"])
        before = {"spent_on": row["spent_on"].isoformat(), "category": row["category"], "amount_minor": row["amount_minor"],
                  "payment_account_id": row["payment_account_id"], "note": row["note"]}
        after = _values(e)
        changed = [k for k in after if after[k] != before[k]]
        new_receipt = e.receipt_key and e.receipt_key != row["receipt_key"]
        if not changed and not new_receipt:
            raise Refused(422, "Nothing has been changed.", "no_change")
        if new_receipt:
            _claim(connection, e.receipt_key, actor.user_id, expense_id)  # type: ignore[arg-type]
        connection.execute(text("UPDATE expenses SET spent_on = :d, category = :c, amount_minor = :a, payment_account_id = :acc, note = :n,"
                                " receipt_key = coalesce(:k, receipt_key) WHERE id = :id"),
                           {"d": e.spent_on, "c": e.category, "a": e.amount_minor, "acc": e.payment_account_id, "n": e.note,
                            "k": e.receipt_key if new_receipt else None, "id": expense_id})
        finance.audit(connection, actor, "expense_corrected", "expense", expense_id, reason=reason,
                      before={k: before[k] for k in changed} | ({"receipt": bool(row["receipt_key"])} if new_receipt else {}),
                      after={k: after[k] for k in changed} | ({"receipt": True} if new_receipt else {}))
        return _read(connection, expense_id)


def void(actor: finance.Actor, expense_id: str, reason: str) -> Expense:
    reason = " ".join((reason or "").split())
    if not reason:
        raise Refused(422, "Say why it's voided.", "reason_required")
    with agencies.application_engine().begin() as connection:
        row = connection.execute(text("SELECT state FROM expenses WHERE id = :id FOR UPDATE"), {"id": expense_id}).mappings().one_or_none()
        if row is None:
            raise Refused(404, "Expense not found.", "not_found")
        if row["state"] != "active":
            raise Refused(409, "This expense is already voided.", "voided")
        connection.execute(text("UPDATE expenses SET state = 'voided', voided_at = :n, voided_by_user_id = :u, void_reason = :r WHERE id = :id"),
                           {"n": _now(), "u": actor.user_id, "r": reason, "id": expense_id})
        finance.audit(connection, actor, "expense_voided", "expense", expense_id, reason=reason)
        return _read(connection, expense_id)


def list_expenses(*, state: str = "active", limit: int = 200) -> list[Expense]:
    with agencies.application_engine().begin() as connection:
        rows = connection.execute(text(_SELECT + " WHERE e.state = :s ORDER BY e.spent_on DESC, e.number DESC LIMIT :l"),
                                  {"s": state, "l": limit}).mappings().all()
    return [_expense(r) for r in rows]


def receipt_key(expense_id: str) -> str:
    with agencies.application_engine().begin() as connection:
        key = connection.scalar(text("SELECT receipt_key FROM expenses WHERE id = :id"), {"id": expense_id})
    if not key:
        raise Refused(404, "No receipt has been attached to this expense.", "no_receipt")
    return key
