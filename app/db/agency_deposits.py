"""Agency deposits (frontend issue 381, phase 1: manual bank transfer; migration 0062).

An agency says "I paid Travelian into this account" with a receipt. Nothing is credited until Finance approves it: approval
credits the agency wallet through agency_wallets.add_entry_in (kind 'deposit') in the SAME transaction that marks the deposit
approved. The deposit row is locked (SELECT ... FOR UPDATE) and must still be pending, so a second or concurrent approval
is refused. Money is integer paisa. Approval is final; a mistake is fixed with a wallet correction (adjustment) entry.
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone

from sqlalchemy import text

from app.db import agencies, agency_wallets as wallets, finance
from app.db.payment_accounts import Account, list_accounts

Refused = finance.FinanceRefused
STATUSES = ("pending", "approved", "rejected")
MAX_AMOUNT_MINOR = 100_000_000_000


def available(connection=None) -> bool:
    def check(c) -> bool:
        return bool(c.scalar(text("SELECT to_regclass('agency_deposits') IS NOT NULL")))
    if connection is not None:
        return check(connection)
    with agencies.application_engine().begin() as c:
        return check(c)


def _require(connection) -> None:
    if not available(connection):
        raise Refused(503, "Agency deposits need the latest Finance update on the server (migration 0062).", "not_migrated")


@dataclass
class Deposit:
    id: str
    agency_id: str
    agency_name: str
    submitted_by_user_id: str
    submitted_by_name: str | None
    submitted_by_email: str | None
    account_id: str
    account_label: str
    bank_name: str | None
    account_title: str | None
    amount_minor: int
    paid_on: date
    reference: str
    note: str | None
    receipt_key: str
    receipt_type: str
    receipt_size: int
    status: str
    created_at: datetime
    reviewed_at: datetime | None
    reviewed_by_name: str | None
    rejection_reason: str | None
    wallet_entry_id: str | None


_SELECT = """
    SELECT d.id, d.agency_id, a.name AS agency_name, d.submitted_by_user_id,
           coalesce(nullif(s.display_name, ''), s.email) AS submitted_by_name, s.email AS submitted_by_email,
           d.account_id, p.label AS account_label, p.bank_name, p.account_title, d.amount_minor, d.paid_on, d.reference, d.note,
           d.receipt_key, d.receipt_type, d.receipt_size, d.status, d.created_at, d.reviewed_at,
           coalesce(nullif(r.display_name, ''), r.email) AS reviewed_by_name, d.rejection_reason, d.wallet_entry_id
    FROM agency_deposits d
    JOIN agencies a ON a.id = d.agency_id
    JOIN users s ON s.id = d.submitted_by_user_id
    JOIN payment_accounts p ON p.id = d.account_id
    LEFT JOIN users r ON r.id = d.reviewed_by_user_id
"""


def _deposit(row) -> Deposit:
    return Deposit(**{**dict(row), "amount_minor": int(row["amount_minor"])})


def _get(connection, deposit_id: str, agency_id: str | None = None) -> Deposit:
    where, params = "d.id = :id", {"id": deposit_id}
    if agency_id is not None:
        where += " AND d.agency_id = :agency"
        params["agency"] = agency_id
    row = connection.execute(text(f"{_SELECT} WHERE {where}"), params).mappings().one_or_none()
    if row is None:
        raise Refused(404, "Deposit not found.", "not_found")
    return _deposit(row)


# ---------------------------------------------------------------------------------------------------------- the agency's side

def receiving_accounts() -> list[Account]:
    """The accounts an agency may pay into: Travelian's active receiving accounts."""
    return list_accounts(include_inactive=False)


_SAME = ("(lower(d.reference) = lower(:ref) OR (d.amount_minor = :amount AND d.account_id = :account AND d.paid_on = :paid_on))")


def duplicates(connection, *, agency_id: str | None, reference: str, amount_minor: int, account_id: str, paid_on: date) -> list[Deposit]:
    """Deposits with the same reference, or the same amount, account and date. `agency_id` None looks across all agencies (Finance)."""
    scope = "" if agency_id is None else " AND d.agency_id = :agency"
    rows = connection.execute(text(f"{_SELECT} WHERE {_SAME}{scope} ORDER BY d.created_at DESC LIMIT 20"),
                              {"ref": reference.strip(), "amount": amount_minor, "account": account_id, "paid_on": paid_on, "agency": agency_id}).mappings().all()
    return [_deposit(r) for r in rows]


def _clean(reference: str, note: str | None, amount_minor: int, paid_on: date) -> tuple[str, str | None]:
    reference = " ".join((reference or "").split())
    note = " ".join((note or "").split()) or None
    if not reference:
        raise Refused(422, "Enter the transaction ID or slip number.", "reference_required")
    if len(reference) > 120 or (note and len(note) > 500):
        raise Refused(422, "The reference can have up to 120 characters and the description up to 500.", "too_long")
    if not 0 < amount_minor <= MAX_AMOUNT_MINOR:
        raise Refused(422, "Enter the amount you sent.", "invalid_amount")
    if paid_on > datetime.now(timezone.utc).date() + timedelta(days=1):
        raise Refused(422, "The payment date can't be in the future.", "invalid_date")
    return reference, note


def check_duplicates(agency_id: str, *, reference: str, amount_minor: int, account_id: str, paid_on: date) -> list[Deposit]:
    reference = " ".join((reference or "").split())
    with agencies.application_engine().begin() as connection:
        _require(connection)
        return duplicates(connection, agency_id=agency_id, reference=reference, amount_minor=amount_minor, account_id=account_id, paid_on=paid_on)


def submit(actor: finance.Actor, agency_id: str, *, account_id: str, amount_minor: int, paid_on: date, reference: str, note: str | None,
           receipt_key: str, receipt_type: str, receipt_size: int) -> tuple[Deposit, list[Deposit]]:
    """Save a pending deposit. Returns it with any earlier deposit of the same agency that looks like it (a warning only)."""
    reference, note = _clean(reference, note, amount_minor, paid_on)
    with agencies.application_engine().begin() as connection:
        _require(connection)
        if not connection.scalar(text("SELECT 1 FROM payment_accounts WHERE id = :id AND active AND method <> 'cash'"), {"id": account_id}):
            raise Refused(422, "Choose the Travelian account you paid into from the list.", "unknown_account")
        if connection.scalar(text("SELECT 1 FROM agency_deposits WHERE receipt_key = :k"), {"k": receipt_key}):
            raise Refused(409, "This receipt was already used for a deposit. Upload it again.", "receipt_used")
        similar = duplicates(connection, agency_id=agency_id, reference=reference, amount_minor=amount_minor, account_id=account_id, paid_on=paid_on)
        deposit_id = str(uuid.uuid4())
        connection.execute(text(
            "INSERT INTO agency_deposits (id, agency_id, submitted_by_user_id, account_id, amount_minor, paid_on, reference, note,"
            " receipt_key, receipt_type, receipt_size) VALUES (:id, :agency, :user, :account, :amount, :paid_on, :ref, :note, :key, :type, :size)"),
            {"id": deposit_id, "agency": agency_id, "user": actor.user_id, "account": account_id, "amount": amount_minor, "paid_on": paid_on,
             "ref": reference, "note": note, "key": receipt_key, "type": receipt_type, "size": receipt_size})
        finance.audit(connection, actor, "agency_deposit_submitted", "agency_deposit", deposit_id,
                      after={"agency_id": agency_id, "account_id": account_id, "amount_minor": amount_minor, "paid_on": paid_on,
                             "reference": reference, "possible_duplicates": [d.id for d in similar]})
        return _get(connection, deposit_id), similar


def agency_list(agency_id: str, status: str | None, limit: int, offset: int) -> tuple[list[Deposit], int]:
    where, params = "d.agency_id = :agency", {"agency": agency_id, "limit": limit, "offset": offset}
    if status:
        where += " AND d.status = :status"
        params["status"] = status
    with agencies.application_engine().begin() as connection:
        _require(connection)
        rows = connection.execute(text(f"{_SELECT} WHERE {where} ORDER BY d.created_at DESC, d.id LIMIT :limit OFFSET :offset"), params).mappings().all()
        total = connection.scalar(text(f"SELECT count(*) FROM agency_deposits d WHERE {where}"), params)
    return [_deposit(r) for r in rows], int(total)


def agency_get(agency_id: str, deposit_id: str) -> Deposit:
    """One of the agency's own deposits; another agency's is 'not found'."""
    with agencies.application_engine().begin() as connection:
        _require(connection)
        return _get(connection, deposit_id, agency_id)


# ---------------------------------------------------------------------------------------------------------- Finance's side

def admin_list(*, status: str | None, agency_id: str | None, account_id: str | None, date_from: date | None, date_to: date | None,
               search: str | None, limit: int, offset: int) -> tuple[list[Deposit], int]:
    where, params = ["true"], {"limit": limit, "offset": offset}
    for column, key, value in (("d.status", "status", status), ("d.agency_id", "agency", agency_id), ("d.account_id", "account", account_id)):
        if value:
            where.append(f"{column} = :{key}")
            params[key] = value
    if date_from:
        where.append("d.paid_on >= :date_from")
        params["date_from"] = date_from
    if date_to:
        where.append("d.paid_on <= :date_to")
        params["date_to"] = date_to
    if search and search.strip():
        where.append("d.reference ILIKE :search ESCAPE '\\'")
        params["search"] = "%" + search.strip().replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_") + "%"
    clause = " AND ".join(where)
    # Pending first (oldest waiting first), then the rest newest first.
    order = "(d.status <> 'pending'), CASE WHEN d.status = 'pending' THEN d.created_at END ASC, d.created_at DESC, d.id"
    with agencies.application_engine().begin() as connection:
        _require(connection)
        rows = connection.execute(text(f"{_SELECT} WHERE {clause} ORDER BY {order} LIMIT :limit OFFSET :offset"), params).mappings().all()
        total = connection.scalar(text(f"SELECT count(*) FROM agency_deposits d WHERE {clause}"), params)
    return [_deposit(r) for r in rows], int(total)


def pending_count() -> int:
    with agencies.application_engine().begin() as connection:
        _require(connection)
        return int(connection.scalar(text("SELECT count(*) FROM agency_deposits WHERE status = 'pending'")))


def admin_get(deposit_id: str) -> tuple[Deposit, list[Deposit]]:
    """The deposit and the other deposits (any agency) with the same reference, or the same amount, account and date."""
    with agencies.application_engine().begin() as connection:
        _require(connection)
        deposit = _get(connection, deposit_id)
        similar = duplicates(connection, agency_id=None, reference=deposit.reference, amount_minor=deposit.amount_minor,
                             account_id=deposit.account_id, paid_on=deposit.paid_on)
    return deposit, [d for d in similar if d.id != deposit.id]


def _lock_pending(connection, actor: finance.Actor, deposit_id: str):
    row = connection.execute(text("SELECT id, status, submitted_by_user_id FROM agency_deposits WHERE id = :id FOR UPDATE"),
                             {"id": deposit_id}).mappings().one_or_none()
    if row is None:
        raise Refused(404, "Deposit not found.", "not_found")
    if row["status"] != "pending":
        raise Refused(409, f"This deposit was already {row['status']}. It can't be changed; correct the wallet with an adjustment if needed.", "already_reviewed")
    if row["submitted_by_user_id"] == actor.user_id:
        raise Refused(403, "You can't approve or reject a deposit you submitted yourself.", "own_deposit")
    return row


def approve(actor: finance.Actor, deposit_id: str) -> Deposit:
    """Credit exactly the submitted amount to the agency wallet (kind 'deposit', with the deposit's reference and account) and mark
    the deposit approved, in one transaction. Final: no undo."""
    with agencies.application_engine().begin() as connection:
        _require(connection)
        _lock_pending(connection, actor, deposit_id)
        deposit = _get(connection, deposit_id)
        entry_id = str(uuid.uuid4())
        after = wallets.add_entry_in(connection, actor, deposit.agency_id, kind="deposit", amount_minor=deposit.amount_minor,
                                     reference=deposit.reference, reason=None, occurred_at=datetime.now(timezone.utc),
                                     account_id=deposit.account_id, entry_id=entry_id)
        connection.execute(text("UPDATE agency_deposits SET status = 'approved', reviewed_by_user_id = :u, reviewed_at = now(),"
                                " wallet_entry_id = :e WHERE id = :id"), {"u": actor.user_id, "e": entry_id, "id": deposit_id})
        finance.audit(connection, actor, "agency_deposit_approved", "agency_deposit", deposit_id,
                      before={"status": "pending"},
                      after={"status": "approved", "agency_id": deposit.agency_id, "amount_minor": deposit.amount_minor,
                             "wallet_entry_id": entry_id, "wallet_balance_minor": after.balance_minor})
        return _get(connection, deposit_id)


def reject(actor: finance.Actor, deposit_id: str, reason: str) -> Deposit:
    reason = " ".join((reason or "").split())
    if not reason:
        raise Refused(422, "Enter the reason so the agency knows what to fix.", "reason_required")
    if len(reason) > 500:
        raise Refused(422, "The reason can have up to 500 characters.", "too_long")
    with agencies.application_engine().begin() as connection:
        _require(connection)
        _lock_pending(connection, actor, deposit_id)
        connection.execute(text("UPDATE agency_deposits SET status = 'rejected', reviewed_by_user_id = :u, reviewed_at = now(),"
                                " rejection_reason = :why WHERE id = :id"), {"u": actor.user_id, "why": reason, "id": deposit_id})
        finance.audit(connection, actor, "agency_deposit_rejected", "agency_deposit", deposit_id,
                      before={"status": "pending"}, after={"status": "rejected"}, reason=reason)
        return _get(connection, deposit_id)
