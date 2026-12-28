"""B2B agency wallets (decision D3: wallets exist for B2B agencies only; B2C customers pay per booking).

Each agency's balance is the sum of its append-only agency_wallet_entries: deposits (money the agency paid into a Travelian
account) and adjustments (+/- with a reason). A wallet never goes below zero. Migration 0038; before it, `available()` is
False and the routes say so.

Held bookings (travelian#497): what is still due on an agency's running holds is set aside from its wallet. Nothing is stored and
no ledger entry is written: it is worked out from the holds each time, so it is released when a hold expires or is cancelled and
used when the booking is paid. Everything that takes money out of a wallet locks it (`lock_wallet`) and then spends no more
than `available_balance`.
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass
from datetime import datetime, timezone

from sqlalchemy import text

from app.core.test_provider import is_test_reference, not_test_sql
from app.db import agencies, finance
from app.db.supplier_ledger import _roles

Refused = finance.FinanceRefused
KINDS = ("deposit", "adjustment")  # what staff may add; "booking_payment" is only written by pay_booking


def available(connection=None) -> bool:
    def check(c) -> bool:
        return bool(c.scalar(text("SELECT to_regclass('agency_wallet_entries') IS NOT NULL")))
    if connection is not None:
        return check(connection)
    with agencies.application_engine().begin() as c:
        return check(c)


@dataclass
class Wallet:
    agency_id: str
    agency_name: str
    agency_status: str
    balance_minor: int
    deposits_minor: int
    last_deposit_at: datetime | None
    low_minor: int | None

    def is_low(self, held_minor: int) -> bool | None:
        """Low on what can still be spent: the balance less what is set aside for held bookings (travelian#497)."""
        return None if self.low_minor is None else self.balance_minor - held_minor < self.low_minor


_WALLETS = """
    SELECT a.id, a.name, a.status, a.wallet_low_minor,
           COALESCE(SUM(e.amount_minor), 0) AS balance,
           COALESCE(SUM(e.amount_minor) FILTER (WHERE e.kind = 'deposit'), 0) AS deposits,
           MAX(e.occurred_at) FILTER (WHERE e.kind = 'deposit') AS last_deposit
    FROM agencies a LEFT JOIN agency_wallet_entries e ON e.agency_id = a.id
"""


def _wallet(row) -> Wallet:
    return Wallet(row["id"], row["name"], row["status"], int(row["balance"]), int(row["deposits"]), row["last_deposit"], row["wallet_low_minor"])


def wallets() -> list[Wallet]:
    with agencies.application_engine().begin() as connection:
        _require(connection)
        rows = connection.execute(text(_WALLETS + " GROUP BY a.id ORDER BY a.name")).mappings().all()
    return [_wallet(r) for r in rows]


def wallet(connection, agency_id: str) -> Wallet:
    row = connection.execute(text(_WALLETS + " WHERE a.id = :a GROUP BY a.id"), {"a": agency_id}).mappings().one_or_none()
    if row is None:
        raise Refused(404, "Agency not found.", "not_found")
    return _wallet(row)


def _require(connection) -> None:
    if not available(connection):
        raise Refused(503, "Agency wallets need the latest Finance update on the server (migration 0038).", "not_migrated")


@dataclass
class Entry:
    at: datetime
    kind: str
    amount_minor: int
    balance_minor: int
    reference: str | None
    reason: str | None
    account: str | None
    by_role: str | None


def statement(agency_id: str) -> tuple[Wallet, list[Entry]]:
    with agencies.application_engine().begin() as connection:
        _require(connection)
        w = wallet(connection, agency_id)
        rows = connection.execute(text(
            "SELECT e.occurred_at, e.kind, e.amount_minor, e.reference, e.reason, p.label AS account, e.created_by_user_id"
            " FROM agency_wallet_entries e LEFT JOIN payment_accounts p ON p.id = e.account_id"
            " WHERE e.agency_id = :a ORDER BY e.occurred_at, e.created_at"), {"a": agency_id}).mappings().all()
        roles = _roles(connection, {r["created_by_user_id"] for r in rows if r["created_by_user_id"]})
    running, out = 0, []
    for r in rows:
        running += int(r["amount_minor"])
        out.append(Entry(r["occurred_at"], r["kind"], int(r["amount_minor"]), running, r["reference"], r["reason"], r["account"],
                         roles.get(r["created_by_user_id"]) if r["created_by_user_id"] else "system"))
    return w, out


def add_entry(actor: finance.Actor, agency_id: str, *, kind: str, amount_minor: int, reference: str | None, reason: str | None,
              occurred_at: datetime, account_id: str | None) -> Wallet:
    with agencies.application_engine().begin() as connection:
        return add_entry_in(connection, actor, agency_id, kind=kind, amount_minor=amount_minor, reference=reference, reason=reason,
                            occurred_at=occurred_at, account_id=account_id)


def add_entry_in(connection, actor: finance.Actor, agency_id: str, *, kind: str, amount_minor: int, reference: str | None,
                 reason: str | None, occurred_at: datetime, account_id: str | None, entry_id: str | None = None) -> Wallet:
    """add_entry inside the caller's transaction (an approved agency deposit credits the wallet in the same transaction that
    marks the deposit approved, gateway#381). `entry_id` lets the caller link the entry it is creating."""
    reference, reason = (reference or "").strip() or None, (reason or "").strip() or None
    if kind not in KINDS:
        raise Refused(422, "Choose deposit or adjustment.", "invalid_kind")
    if kind == "deposit" and amount_minor <= 0:
        raise Refused(422, "Enter the amount deposited.", "invalid_amount")
    if kind == "deposit" and not (reference and account_id):
        raise Refused(422, "Enter the transfer reference and the account the money arrived in.", "reference_required")
    if kind == "adjustment" and (amount_minor == 0 or not reason):
        raise Refused(422, "Enter the correction (+ or -) and why.", "reason_required")
    if occurred_at.tzinfo is None or occurred_at > datetime.now(timezone.utc):
        raise Refused(422, "Enter when it happened (not in the future).", "invalid_time")
    _require(connection)
    lock_wallet(connection, agency_id)
    before = wallet(connection, agency_id)
    if account_id and not connection.scalar(text("SELECT 1 FROM payment_accounts WHERE id = :id AND method <> 'cash'"), {"id": account_id}):
        raise Refused(422, "Choose the account from the list.", "unknown_account")
    if before.balance_minor + amount_minor < 0:
        raise Refused(409, f"That would take {before.agency_name}'s wallet below zero. Nothing was saved.", "negative_balance")
    if amount_minor < 0 and -amount_minor > (free := available_balance(connection, agency_id)):
        raise Refused(409, f"Rs {(before.balance_minor - free) // 100:,} of {before.agency_name}'s wallet is set aside for held bookings,"
                           f" so only Rs {free // 100:,} can be taken. Nothing was saved.", "held_for_bookings")
    entry_id = entry_id or str(uuid.uuid4())
    connection.execute(text(
        "INSERT INTO agency_wallet_entries (id, agency_id, kind, amount_minor, reference, reason, account_id, occurred_at, created_by_user_id)"
        " VALUES (:id, :a, :k, :m, :ref, :why, :acc, :at, :u)"),
        {"id": entry_id, "a": agency_id, "k": kind, "m": amount_minor, "ref": reference, "why": reason, "acc": account_id,
         "at": occurred_at, "u": actor.user_id})
    finance.audit(connection, actor, f"agency_wallet_{kind}", "agency_wallet", agency_id,
                  before={"balance_minor": before.balance_minor}, after={"amount_minor": amount_minor, "reference": reference},
                  reason=reason)
    return wallet(connection, agency_id)


def charge_servicing(connection, actor: finance.Actor, agency_id: str, *, amount_minor: int, reference: str, reason: str) -> str:
    """travelian#495: take a reissue, void or penalty charge from the agency's wallet (a negative amount gives it back), inside
    the caller's transaction. Money set aside for held bookings (travelian#497) is not taken. Never part of an amount:
    refused, so the caller saves nothing. Returns the entry id."""
    _require(connection)
    lock_wallet(connection, agency_id)
    w = wallet(connection, agency_id)
    if amount_minor > (free := available_balance(connection, agency_id)):
        held = "" if free >= w.balance_minor else f", Rs {(w.balance_minor - free) / 100:,.2f} of it set aside for held bookings,"
        raise Refused(409, f"{w.agency_name}'s wallet has Rs {w.balance_minor / 100:,.2f}{held} and this charge is Rs {amount_minor / 100:,.2f}. "
                           "Nothing was saved. Add funds to the wallet first.", "insufficient_wallet")
    entry_id = str(uuid.uuid4())
    add_entry_in(connection, actor, agency_id, kind="adjustment", amount_minor=-amount_minor, reference=reference, reason=reason,
                 occurred_at=datetime.now(timezone.utc), account_id=None, entry_id=entry_id)
    return entry_id


def set_low(actor: finance.Actor, agency_id: str, low_minor: int | None) -> Wallet:
    if low_minor is not None and low_minor < 0:
        raise Refused(422, "Enter an amount of zero or more, or leave it empty.", "invalid_amount")
    with agencies.application_engine().begin() as connection:
        _require(connection)
        before = wallet(connection, agency_id)
        connection.execute(text("UPDATE agencies SET wallet_low_minor = :m WHERE id = :a"), {"m": low_minor, "a": agency_id})
        finance.audit(connection, actor, "agency_wallet_low_set", "agency_wallet", agency_id,
                      before={"wallet_low_minor": before.low_minor}, after={"wallet_low_minor": low_minor})
        return wallet(connection, agency_id)


# ---------- money set aside for held bookings (travelian#497) ----------

@dataclass
class Hold:
    agency_id: str
    booking_id: str
    due_minor: int


def running_holds(connection, agency_id: str | None = None) -> list[Hold]:
    """Agencies' running holds that are not fully paid, oldest first (the order money is set aside in)."""
    rows = connection.execute(text(f"""
        SELECT owner, id, due FROM (
          SELECT COALESCE(b.agency_id, x.agency_id) AS owner, b.id, b.created_at,
                 COALESCE(b.total_minor, 0)
                   - COALESCE((SELECT SUM(p.amount_minor) FROM booking_payments p WHERE p.booking_id = b.id), 0) AS due
            FROM bookings b
            LEFT JOIN agency_cognito_assignments x ON b.agency_id IS NULL AND x.user_id = b.created_by_user_id
           WHERE b.booking_status IN ('held', 'pending_payment') AND (b.hold_expires_at IS NULL OR b.hold_expires_at > now())
             AND b.currency = 'PKR' AND COALESCE(b.supplier_response ->> 'sandbox', 'false') <> 'true' AND {not_test_sql()}
        ) h WHERE owner IS NOT NULL AND due > 0 AND (CAST(:a AS text) IS NULL OR owner = :a) ORDER BY created_at, id"""),
        {"a": agency_id}).mappings().all()
    return [Hold(r["owner"], r["id"], int(r["due"])) for r in rows]


def set_aside(balance_minor: int, holds: list[Hold]) -> dict[str, int]:
    """{booking_id: paisa set aside} from one agency's balance. Oldest hold first; when the wallet is short, only what is there."""
    left, out = max(balance_minor, 0), {}
    for hold in holds:
        out[hold.booking_id] = min(hold.due_minor, left)
        left -= out[hold.booking_id]
    return out


@dataclass
class Holds:
    """One agency's running holds against its balance."""
    count: int = 0
    due_minor: int = 0
    held_minor: int = 0


def holds_summary(balances: dict[str, int], agency_id: str | None = None) -> dict[str, Holds]:
    """{agency_id: Holds} for the agencies with running holds; `balances` is {agency_id: wallet balance}."""
    with agencies.application_engine().begin() as connection:
        holds = running_holds(connection, agency_id)
    out: dict[str, Holds] = {}
    for hold in holds:
        summary = out.setdefault(hold.agency_id, Holds())
        summary.count += 1
        summary.due_minor += hold.due_minor
        summary.held_minor = min(summary.due_minor, max(balances.get(hold.agency_id, 0), 0))
    return out


def lock_wallet(connection, agency_id: str) -> None:
    """Held to the end of the transaction: two spends of one wallet can't both pass the check."""
    connection.execute(text("SELECT pg_advisory_xact_lock(hashtext(:k))"), {"k": f"agency_wallet:{agency_id}"})


def available_balance(connection, agency_id: str, *, for_booking_id: str | None = None) -> int:
    """What may be taken from the wallet now: the balance less what is set aside for held bookings. When paying a booking, pass
    its id: its own set-aside money is for this payment. Call `lock_wallet` first when the result decides a spend."""
    balance = wallet(connection, agency_id).balance_minor
    reserved = set_aside(balance, running_holds(connection, agency_id))
    return balance - sum(amount for booking_id, amount in reserved.items() if booking_id != for_booking_id)


def spendable(agency_id: str) -> int:
    """available_balance() in its own transaction, for an early check before anything is booked."""
    with agencies.application_engine().begin() as connection:
        _require(connection)
        return available_balance(connection, agency_id)


# ---------- an agency's own view, and paying a held booking from the wallet ----------

def agency_statement(agency_id: str) -> tuple[int, list[Entry]]:
    """The wallet as the agency sees it: balance and entries, no staff names."""
    wallet_row, entries = statement(agency_id)
    return wallet_row.balance_minor, entries


def pay_booking(agency_id: str, reference: str, user_id: str) -> tuple[int, int, str]:
    """Pay what is still due on one of the agency's own held bookings from its wallet, in one transaction (the wallet and the
    booking are locked, so two payments can't both pass). Returns (amount paid, wallet balance after, payment status).
    Refused (never partial) when the wallet, less what is set aside for other held bookings, holds less than what is due."""
    from app.db import booking_payments as payments, test_ledger
    from app.db.supplier_bookings import _event

    with agencies.application_engine().begin() as connection:
        _require(connection)
        lock_wallet(connection, agency_id)
        booking = connection.execute(
            text("SELECT b.id, b.currency, b.total_minor, b.booking_status, b.hold_expires_at <= now() AS hold_over,"
                 " COALESCE(b.supplier_response -> 'price_change' ->> 'accepted', 'true') = 'false' AS price_change_pending,"
                 " COALESCE(b.supplier_response ->> 'sandbox', 'false') = 'true' AS sandbox"
                 " FROM bookings b WHERE b.reference = :r AND (b.agency_id = :a OR (b.agency_id IS NULL AND b.created_by_user_id IN"
                 " (SELECT user_id FROM agency_cognito_assignments WHERE agency_id = :a))) FOR UPDATE"), {"r": reference, "a": agency_id},
        ).mappings().one_or_none()
        if booking is None:
            raise Refused(404, "Booking not found.", "not_found")
        if booking["sandbox"]:
            raise Refused(409, "This is a test booking with no real seat: it can't take a payment.", "test_booking")
        if booking["booking_status"] in payments.CLOSED_STATUSES:
            raise Refused(409, "This booking is closed and can't take a payment.", "closed")
        if booking["booking_status"] in ("held", "pending_payment") and booking["hold_over"]:
            raise Refused(409, "The hold has expired. Search again and hold new seats.", "hold_expired")
        if booking["price_change_pending"]:
            raise Refused(409, "The supplier held the seats at a different price. Travelian's team will confirm the new price first.", "price_change")
        if booking["currency"] != "PKR":
            raise Refused(409, "Only Rs bookings can be paid from the wallet.", "currency")
        paid = connection.scalar(text("SELECT COALESCE(SUM(amount_minor), 0) FROM booking_payments WHERE booking_id = :b"), {"b": booking["id"]})
        due = int(booking["total_minor"] or 0) - int(paid)
        if due <= 0:
            raise Refused(409, "Nothing is due on this booking.", "nothing_due")
        balance = wallet(connection, agency_id).balance_minor
        if is_test_reference(reference):
            # travelian#380: the test ledger only; the wallet keeps its balance and nothing is checked against it.
            paid_now = test_ledger.paid_minor(connection, booking["id"])
            due = int(booking["total_minor"] or 0) - paid_now
            if due <= 0:
                raise Refused(409, "Nothing is due on this booking.", "nothing_due")
            test_ledger.add_payment(connection, booking["id"], amount_minor=due, currency="PKR", method="wallet",
                                    received_into="Test ledger: agency wallet", reference=f"WALLET-{reference}", received_at=None,
                                    actor_user_id=user_id)
            status = payments.payment_status(paid_now + due, int(booking["total_minor"]))
            connection.execute(text("UPDATE bookings SET payment_status = :s, updated_at = now(), revision = revision + 1 WHERE id = :b"),
                               {"s": status, "b": booking["id"]})
            _event(connection, booking["id"], user_id, "payment_recorded", {
                "amount_minor": due, "currency": "PKR", "method": "wallet", "received_into": "Test ledger: agency wallet",
                "payer_reference": f"WALLET-{reference}", "payment_status": status})
            return due, balance, status
        free = available_balance(connection, agency_id, for_booking_id=booking["id"])
        if free < due:
            held = "" if free >= balance else f", Rs {(balance - free) // 100:,} of it is set aside for other held bookings"
            raise Refused(409, f"Your wallet has Rs {balance // 100:,}{held} and Rs {due // 100:,} is due. Nothing was paid. Ask Travelian to add funds to your wallet.", "insufficient_wallet")
        connection.execute(text(
            "INSERT INTO agency_wallet_entries (id, agency_id, kind, amount_minor, reference, reason, account_id, occurred_at, created_by_user_id)"
            " VALUES (:id, :a, 'booking_payment', :m, :ref, NULL, NULL, now(), :u)"),
            {"id": str(uuid.uuid4()), "a": agency_id, "m": -due, "ref": reference, "u": user_id})
        payment_id = str(uuid.uuid4())
        connection.execute(text(
            "INSERT INTO booking_payments (id, booking_id, amount_minor, currency, method, received_into, account_id, reference, received_at, recorded_by_user_id)"
            " VALUES (:id, :b, :m, 'PKR', 'wallet', 'Agency wallet', NULL, :ref, now(), :u)"),
            {"id": payment_id, "b": booking["id"], "m": due, "ref": f"WALLET-{reference}", "u": user_id})
        status = payments.payment_status(int(paid) + due, int(booking["total_minor"]))
        connection.execute(text("UPDATE bookings SET payment_status = :s, updated_at = now(), revision = revision + 1 WHERE id = :b"),
                           {"s": status, "b": booking["id"]})
        _event(connection, booking["id"], user_id, "payment_recorded", {
            "amount_minor": due, "currency": "PKR", "method": "wallet", "received_into": "Agency wallet",
            "payer_reference": f"WALLET-{reference}", "payment_status": status})
        return due, balance - due, status


def refund_if_wallet_paid(reference: str) -> int:
    """A booking paid from an agency wallet that then couldn't be made: put what was taken back, once (safe to call again; does
    nothing for a booking that wasn't paid from a wallet). Returns the amount returned (0 when nothing was due back)."""
    from app.db.supplier_bookings import _event

    with agencies.application_engine().begin() as connection:
        if not available(connection):
            return 0
        booking = connection.execute(text("SELECT id, agency_id FROM bookings WHERE reference = :r FOR UPDATE"), {"r": reference}).mappings().one_or_none()
        if booking is None or booking["agency_id"] is None:
            return 0
        connection.execute(text("SELECT pg_advisory_xact_lock(hashtext(:k))"), {"k": f"agency_wallet:{booking['agency_id']}"})
        taken = connection.scalar(text("SELECT COALESCE(SUM(amount_minor), 0) FROM booking_payments WHERE booking_id = :b AND method = 'wallet'"), {"b": booking["id"]})
        if not taken or connection.scalar(text("SELECT 1 FROM agency_wallet_entries WHERE agency_id = :a AND reference = :ref"),
                                          {"a": booking["agency_id"], "ref": f"REFUND-{reference}"}):
            return 0
        connection.execute(text(
            "INSERT INTO agency_wallet_entries (id, agency_id, kind, amount_minor, reference, reason, account_id, occurred_at, created_by_user_id)"
            " VALUES (:id, :a, 'adjustment', :m, :ref, :why, NULL, now(), NULL)"),
            {"id": str(uuid.uuid4()), "a": booking["agency_id"], "m": int(taken), "ref": f"REFUND-{reference}",
             "why": f"Returned: booking {reference} could not be confirmed."})
        _event(connection, booking["id"], None, "wallet_refunded", {"amount_minor": int(taken), "reference": f"REFUND-{reference}"})
        return int(taken)


# ---------- the agency's complete account ledger ----------

LEDGER_KINDS = ("booking", "payment", "cancellation", "refund")


def account_ledger(agency_id: str) -> list[dict]:
    """Everything between the agency and Travelian, oldest first, with a running balance (what the agency owes; a minus is
    Travelian owing the agency): bookings charged (debit), payments of any method (credit), a cancelled or expired booking's
    charge taken off (credit), and money returned (debit: a refund paid, or money put back in the wallet). Rs only."""
    scope = (f" {not_test_sql()} AND b.currency = 'PKR' AND b.booking_status NOT IN ('hold_pending', 'hold_failed', 'hold_unrecorded') AND"
             " (b.agency_id = :a OR (b.agency_id IS NULL AND b.created_by_user_id IN (SELECT user_id FROM agency_cognito_assignments WHERE agency_id = :a)))")
    with agencies.application_engine().begin() as connection:
        rows = connection.execute(text(f"""
            SELECT b.created_at AS at, 'booking' AS kind, b.reference, b.product AS note, COALESCE(b.total_minor, 0) AS debit, 0 AS credit
              FROM bookings b WHERE {scope}
            UNION ALL
            SELECT b.updated_at, 'cancellation', b.reference, b.booking_status, 0, COALESCE(b.total_minor, 0)
              FROM bookings b WHERE {scope} AND b.booking_status IN ('cancelled', 'expired')
            UNION ALL
            SELECT p.received_at, 'payment', b.reference, p.method, 0, p.amount_minor
              FROM booking_payments p JOIN bookings b ON b.id = p.booking_id WHERE {scope} AND p.currency = 'PKR'
            UNION ALL
            SELECT r.paid_at, 'refund', b.reference, r.method, r.amount_minor, 0
              FROM refunds r JOIN bookings b ON b.id = r.booking_id WHERE {scope} AND r.status = 'paid' AND r.currency = 'PKR'
            UNION ALL
            SELECT e.occurred_at, 'refund', substr(e.reference, 8), 'wallet', e.amount_minor, 0
              FROM agency_wallet_entries e WHERE e.agency_id = :a AND e.kind = 'adjustment' AND e.reference LIKE 'REFUND-%'
            ORDER BY 1, 2
        """), {"a": agency_id}).mappings().all() if available(connection) else []
        found = _who_flies(connection, scope, agency_id) if rows else {}
    out, balance = [], 0
    for row in rows:
        balance += int(row["debit"]) - int(row["credit"])
        out.append({"at": row["at"], "kind": row["kind"], "reference": row["reference"], "note": row["note"],
                    "debit_minor": int(row["debit"]), "credit_minor": int(row["credit"]), "balance_minor": balance,
                    **found.get(row["reference"], {"pnrs": [], "passengers": [], "ticket_numbers": []})})
    return out


def _who_flies(connection, scope: str, agency_id: str) -> dict[str, dict]:
    """Per booking of this agency: its PNRs, passenger names and ticket numbers, so the statement can be searched.
    A group booking's PNR is the supplier's and is never sent to an agency; its final PNR is."""
    rows = connection.execute(text(f"""
        SELECT b.reference, CASE WHEN b.product IS DISTINCT FROM 'group' THEN b.pnr END AS pnr, b.supplier_response ->> 'final_pnr' AS final_pnr, t.first_name, t.last_name, t.ticket_number
          FROM bookings b LEFT JOIN booking_travelers t ON t.booking_id = b.id WHERE {scope}
         ORDER BY b.reference, t.position
    """), {"a": agency_id}).mappings().all()
    out: dict[str, dict] = {}
    for row in rows:
        item = out.setdefault(row["reference"], {"pnrs": [p for p in dict.fromkeys((row["pnr"], row["final_pnr"])) if p],
                                                 "passengers": [], "ticket_numbers": []})
        name = " ".join(part for part in (row["first_name"], row["last_name"]) if part)
        if name:
            item["passengers"].append(name)
        if row["ticket_number"]:
            item["ticket_numbers"].append(row["ticket_number"])
    return out
