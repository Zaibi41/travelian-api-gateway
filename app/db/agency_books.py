"""An agency's own books (travelian#443, migration 0069).

Every function takes the agency_id from the caller's verified token (or, for Super Admin's read-only view, the agency in
the path) and reads or writes only that agency's rows. Nothing here touches Travelian's finance tables or audit log.
"""

from __future__ import annotations

from datetime import date, datetime, timedelta, timezone
from uuid import uuid4
from zoneinfo import ZoneInfo

from sqlalchemy import text

from app.db import agencies

PKT = ZoneInfo("Asia/Karachi")
CATEGORIES = ("salaries", "rent", "utilities", "software", "marketing", "legal", "other")
MENUS = ("ticket_sales", "expenses", "accounts", "customer_dues")
MAX_AMOUNT_MINOR = 100_000_000_000
#: "Money went into" for an agency with no cash account yet (travelian#546): its Cash account is made on the first receipt.
CASH_CHOICE = "cash"
UPLOAD_VALID = timedelta(days=1)


class Refused(Exception):
    def __init__(self, status: int, message: str, code: str):
        super().__init__(message)
        self.status, self.message, self.code = status, message, code


def today() -> date:
    return datetime.now(PKT).date()


def _db():
    return agencies.application_engine().begin()


def _clean(value: str | None, limit: int, label: str) -> str | None:
    value = " ".join((value or "").split()) or None
    if value and len(value) > limit:
        raise Refused(422, f"Keep the {label} to {limit} characters.", "too_long")
    return value


def _amount(value: int, *, zero: bool = False) -> int:
    if not (0 if zero else 1) <= value <= MAX_AMOUNT_MINOR:
        raise Refused(422, "Enter the amount in rupees.", "invalid_amount")
    return value


def _past(value: date) -> date:
    if value > today():
        raise Refused(422, "The date can't be in the future.", "future_date")
    return value


def _reason(value: str | None) -> str:
    reason = _clean(value, 500, "reason")
    if not reason:
        raise Refused(422, "Say why it's voided.", "reason_required")
    return reason


def _dates(column: str, date_from: date | None, date_to: date | None, where: list[str], params: dict) -> None:
    if date_from:
        where.append(f"{column} >= :date_from")
        params["date_from"] = date_from
    if date_to:
        where.append(f"{column} <= :date_to")
        params["date_to"] = date_to


# ---------- who may use which screen ----------

def access(agency_id: str, user_id: str, role: str) -> dict[str, bool]:
    if role == "agency_owner":
        return dict.fromkeys(MENUS, True)
    with _db() as connection:
        row = connection.execute(text("SELECT * FROM agency_books_access WHERE user_id = :u AND agency_id = :a"),
                                 {"u": user_id, "a": agency_id}).mappings().one_or_none()
    return {menu: bool(row and row[menu]) for menu in MENUS}


def staff_access(agency_id: str) -> list[dict]:
    with _db() as connection:
        rows = connection.execute(text(
            "SELECT u.id AS user_id, coalesce(nullif(u.display_name, ''), u.email, 'Staff') AS name, u.email,"
            " coalesce(x.ticket_sales, false) AS ticket_sales, coalesce(x.expenses, false) AS expenses,"
            " coalesce(x.accounts, false) AS accounts, coalesce(x.customer_dues, false) AS customer_dues"
            " FROM agency_cognito_assignments s JOIN users u ON u.id = s.user_id JOIN roles r ON r.id = u.role_id"
            " LEFT JOIN agency_books_access x ON x.user_id = u.id AND x.agency_id = s.agency_id"
            " WHERE s.agency_id = :a AND r.name = 'agency_staff' ORDER BY 2"), {"a": agency_id}).mappings().all()
    return [dict(row) for row in rows]


def set_staff_access(agency_id: str, actor: str, user_id: str, menus: dict[str, bool]) -> None:
    if user_id not in {row["user_id"] for row in staff_access(agency_id)}:
        raise Refused(404, "No such staff member in your agency.", "not_found")
    with _db() as connection:
        connection.execute(text(
            "INSERT INTO agency_books_access (user_id, agency_id, ticket_sales, expenses, accounts, customer_dues, updated_by_user_id)"
            " VALUES (:u, :a, :ticket_sales, :expenses, :accounts, :customer_dues, :by)"
            " ON CONFLICT (user_id, agency_id) DO UPDATE SET ticket_sales = :ticket_sales, expenses = :expenses,"
            " accounts = :accounts, customer_dues = :customer_dues, updated_by_user_id = :by, updated_at = clock_timestamp()"),
            {"u": user_id, "a": agency_id, "by": actor, **{menu: bool(menus.get(menu)) for menu in MENUS}})


# ---------- accounts ----------

def accounts(agency_id: str) -> list[dict]:
    with _db() as connection:
        rows = connection.execute(text(
            "SELECT a.id, a.kind, a.name, a.active, a.opening_balance_minor, a.opening_balance_minor + coalesce(sum("
            " CASE WHEN e.kind IN ('sale_receipt', 'money_in') THEN e.amount_minor ELSE -e.amount_minor END), 0) AS balance_minor"
            " FROM agency_books_accounts a LEFT JOIN agency_books_entries e ON e.account_id = a.id AND e.state = 'active'"
            " WHERE a.agency_id = :a GROUP BY a.id ORDER BY a.active DESC, a.kind DESC, lower(a.name)"), {"a": agency_id}).mappings().all()
    return [{**row, "balance_minor": int(row["balance_minor"])} for row in rows]


def _name_taken(connection, agency_id: str, name: str, but: str | None = None) -> None:
    if connection.execute(text("SELECT 1 FROM agency_books_accounts WHERE agency_id = :a AND lower(name) = lower(:n) AND id <> :i"),
                          {"a": agency_id, "n": name, "i": but or ""}).first():
        raise Refused(409, "You already have an account with this name.", "duplicate_name")


def add_account(agency_id: str, actor: str, *, kind: str, name: str, opening_balance_minor: int) -> str:
    name = _clean(name, 120, "name")
    if not name:
        raise Refused(422, "Enter the account name.", "name_required")
    if kind not in ("cash", "bank"):
        raise Refused(422, "Choose cash or bank.", "invalid_kind")
    if abs(opening_balance_minor) > MAX_AMOUNT_MINOR:
        raise Refused(422, "Enter the opening balance in rupees.", "invalid_amount")
    account_id = str(uuid4())
    with _db() as connection:
        _name_taken(connection, agency_id, name)
        connection.execute(text(
            "INSERT INTO agency_books_accounts (id, agency_id, kind, name, opening_balance_minor, created_by_user_id)"
            " VALUES (:i, :a, :k, :n, :o, :u)"),
            {"i": account_id, "a": agency_id, "k": kind, "n": name, "o": opening_balance_minor, "u": actor})
    return account_id


def update_account(agency_id: str, account_id: str, *, name: str, opening_balance_minor: int, active: bool) -> None:
    name = _clean(name, 120, "name")
    if not name:
        raise Refused(422, "Enter the account name.", "name_required")
    if abs(opening_balance_minor) > MAX_AMOUNT_MINOR:
        raise Refused(422, "Enter the opening balance in rupees.", "invalid_amount")
    with _db() as connection:
        _name_taken(connection, agency_id, name, account_id)
        if not connection.execute(text(
                "UPDATE agency_books_accounts SET name = :n, opening_balance_minor = :o, active = :v WHERE id = :i AND agency_id = :a"),
                {"n": name, "o": opening_balance_minor, "v": active, "i": account_id, "a": agency_id}).rowcount:
            raise Refused(404, "Account not found.", "not_found")


def _usable_account(connection, agency_id: str, account_id: str, current: str | None = None) -> str:
    active = connection.scalar(text("SELECT active FROM agency_books_accounts WHERE id = :i AND agency_id = :a"),
                               {"i": account_id, "a": agency_id})
    if active is None or (not active and account_id != current):
        raise Refused(422, "Choose one of your accounts.", "invalid_account")
    return account_id


def _receiving_account(connection, agency_id: str, actor: str, account_id: str, may_switch_on: bool) -> tuple[str, bool]:
    """(account id, is it cash) for money received on a sale. CASH_CHOICE is the agency's own cash account: the one it has
    else a new one. A Cash account that was switched off is switched on again only for someone with Accounts & Ledgers
    (may_switch_on), so a receipt can't undo the owner's choice. Call under the agency lock, so there is never a second one."""
    if account_id != CASH_CHOICE:
        kind = connection.scalar(text("SELECT kind FROM agency_books_accounts WHERE id = :i AND agency_id = :a"),
                                 {"i": account_id, "a": agency_id})
        return account_id, kind == "cash"
    row = connection.execute(text("SELECT id, active FROM agency_books_accounts WHERE agency_id = :a AND kind = 'cash'"
                                  " ORDER BY active DESC, created_at LIMIT 1"), {"a": agency_id}).one_or_none()
    if row is not None:
        if not row.active:
            if not may_switch_on:
                raise Refused(422, "Your Cash account is switched off. Ask your agency owner to switch it on.", "cash_off")
            connection.execute(text("UPDATE agency_books_accounts SET active = true WHERE id = :i"), {"i": row.id})
        return row.id, True
    name, number = "Cash", 1
    while connection.execute(text("SELECT 1 FROM agency_books_accounts WHERE agency_id = :a AND lower(name) = lower(:n)"),
                             {"a": agency_id, "n": name}).first():
        number += 1
        name = f"Cash {number}"
    found = str(uuid4())
    connection.execute(text("INSERT INTO agency_books_accounts (id, agency_id, kind, name, opening_balance_minor, created_by_user_id)"
                            " VALUES (:i, :a, 'cash', :n, 0, :u)"), {"i": found, "a": agency_id, "n": name, "u": actor})
    return found, True


# ---------- money movements ----------

_ENTRY_SELECT = """SELECT e.id, e.kind, e.amount_minor, e.entry_date, e.category, e.description, e.state, e.void_reason,
  e.account_id, a.name AS account_name, e.sale_id, s.number AS sale_number, s.passenger_name, e.receipt_key IS NOT NULL AS has_receipt
  FROM agency_books_entries e JOIN agency_books_accounts a ON a.id = e.account_id
  LEFT JOIN agency_books_sales s ON s.id = e.sale_id"""


def entry(agency_id: str, entry_id: str) -> dict:
    with _db() as connection:
        row = connection.execute(text(_ENTRY_SELECT + " WHERE e.id = :i AND e.agency_id = :a"),
                                 {"i": entry_id, "a": agency_id}).mappings().one_or_none()
    if row is None:
        raise Refused(404, "Entry not found.", "not_found")
    return dict(row)


def _insert_entry(connection, agency_id: str, actor: str, *, kind: str, account_id: str, amount_minor: int, entry_date: date,
                  description: str | None, category: str | None = None, sale_id: str | None = None) -> str:
    entry_id = str(uuid4())
    connection.execute(text(
        "INSERT INTO agency_books_entries (id, agency_id, account_id, sale_id, kind, amount_minor, entry_date, category, description,"
        " created_by_user_id) VALUES (:i, :a, :acc, :s, :k, :m, :d, :c, :n, :u)"),
        {"i": entry_id, "a": agency_id, "acc": _usable_account(connection, agency_id, account_id), "s": sale_id, "k": kind,
         "m": _amount(amount_minor), "d": _past(entry_date), "c": category, "n": description, "u": actor})
    return entry_id


def add_money(agency_id: str, actor: str, *, kind: str, account_id: str, amount_minor: int, entry_date: date, description: str) -> str:
    """Money in or out that isn't a ticket payment or an expense (the standalone ledger)."""
    if kind not in ("money_in", "money_out"):
        raise Refused(422, "Choose money in or money out.", "invalid_kind")
    description = _clean(description, 500, "description")
    if not description:
        raise Refused(422, "Say what the money was for.", "description_required")
    with _db() as connection:
        return _insert_entry(connection, agency_id, actor, kind=kind, account_id=account_id, amount_minor=amount_minor,
                             entry_date=entry_date, description=description)


def void_entry(agency_id: str, entry_id: str, reason: str) -> None:
    reason = _reason(reason)
    with _db() as connection:
        state = connection.scalar(text("SELECT state FROM agency_books_entries WHERE id = :i AND agency_id = :a FOR UPDATE"),
                                  {"i": entry_id, "a": agency_id})
        if state is None:
            raise Refused(404, "Entry not found.", "not_found")
        if state != "active":
            raise Refused(409, "This entry is already voided.", "voided")
        connection.execute(text("UPDATE agency_books_entries SET state = 'voided', void_reason = :r, updated_at = clock_timestamp()"
                                " WHERE id = :i"), {"r": reason, "i": entry_id})


def movements(agency_id: str) -> list[dict]:
    """Every active movement of the agency's own accounts, oldest first."""
    with _db() as connection:
        rows = connection.execute(text(_ENTRY_SELECT + " WHERE e.agency_id = :a AND e.state = 'active'"
                                       " ORDER BY e.entry_date, e.created_at"), {"a": agency_id}).mappings().all()
    return [dict(row) for row in rows]


# ---------- expenses ----------

def expenses(agency_id: str, *, date_from: date | None = None, date_to: date | None = None) -> list[dict]:
    where, params = ["e.agency_id = :a", "e.kind = 'expense'", "e.state = 'active'"], {"a": agency_id}
    _dates("e.entry_date", date_from, date_to, where, params)
    with _db() as connection:
        rows = connection.execute(text(_ENTRY_SELECT + " WHERE " + " AND ".join(where) + " ORDER BY e.entry_date DESC, e.created_at DESC"),
                                  params).mappings().all()
    return [dict(row) for row in rows]


def record_upload(agency_id: str, user_id: str, asset_key: str) -> None:
    with _db() as connection:
        connection.execute(text("INSERT INTO agency_books_uploads (asset_key, agency_id, user_id) VALUES (:k, :a, :u)"),
                           {"k": asset_key, "a": agency_id, "u": user_id})


def _claim(connection, agency_id: str, user_id: str, asset_key: str, entry_id: str) -> None:
    row = connection.execute(text("SELECT * FROM agency_books_uploads WHERE asset_key = :k FOR UPDATE"), {"k": asset_key}).mappings().one_or_none()
    if row is None or row["agency_id"] != agency_id or row["user_id"] != user_id or row["claimed_entry_id"] not in (None, entry_id) \
            or row["created_at"] < datetime.now(timezone.utc) - UPLOAD_VALID:
        raise Refused(422, "Upload the receipt again, then save.", "invalid_receipt")
    connection.execute(text("UPDATE agency_books_uploads SET claimed_entry_id = :e WHERE asset_key = :k"), {"e": entry_id, "k": asset_key})
    connection.execute(text("UPDATE agency_books_entries SET receipt_key = :k WHERE id = :e"), {"e": entry_id, "k": asset_key})


def save_expense(agency_id: str, actor: str, entry_id: str | None, *, spent_on: date, category: str, amount_minor: int,
                 account_id: str, description: str | None, receipt_key: str | None) -> str:
    if category not in CATEGORIES:
        raise Refused(422, "Choose the category.", "invalid_category")
    description = _clean(description, 500, "note")
    with _db() as connection:
        if entry_id is None:
            entry_id = _insert_entry(connection, agency_id, actor, kind="expense", account_id=account_id, amount_minor=amount_minor,
                                     entry_date=spent_on, description=description, category=category)
        else:
            row = connection.execute(text("SELECT * FROM agency_books_entries WHERE id = :i AND agency_id = :a AND kind = 'expense' FOR UPDATE"),
                                     {"i": entry_id, "a": agency_id}).mappings().one_or_none()
            if row is None:
                raise Refused(404, "Expense not found.", "not_found")
            if row["state"] != "active":
                raise Refused(409, "A voided expense can't be changed.", "voided")
            connection.execute(text(
                "UPDATE agency_books_entries SET entry_date = :d, category = :c, amount_minor = :m, account_id = :acc, description = :n,"
                " updated_at = clock_timestamp() WHERE id = :i"),
                {"d": _past(spent_on), "c": category, "m": _amount(amount_minor), "n": description, "i": entry_id,
                 "acc": _usable_account(connection, agency_id, account_id, current=row["account_id"])})
        if receipt_key:
            _claim(connection, agency_id, actor, receipt_key, entry_id)
    return entry_id


def receipt_key(agency_id: str, entry_id: str) -> str:
    with _db() as connection:
        key = connection.scalar(text("SELECT receipt_key FROM agency_books_entries WHERE id = :i AND agency_id = :a"),
                                {"i": entry_id, "a": agency_id})
    if not key:
        raise Refused(404, "No receipt has been attached to this expense.", "no_receipt")
    return key


# ---------- ticket sales and what customers owe ----------

_SALE_SELECT = """SELECT s.id, s.number, s.sold_on, s.passenger_name, s.customer_person_id, s.passengers, s.route, s.airline, s.pnr,
  s.ticket_number, s.travel_date, s.return_date, s.supplier_name, s.booking_reference, s.sale_minor, s.cost_minor, s.note, s.state,
  coalesce((SELECT sum(e.amount_minor) FROM agency_books_entries e WHERE e.sale_id = s.id AND e.state = 'active'), 0) AS received_minor,
  NULLIF(TRIM(CONCAT(p.first_name, ' ', p.last_name)), '') AS customer_name,
  CASE WHEN p.phone <> '' THEN concat('+', p.phone_code, ' ', p.phone) END AS customer_phone
  FROM agency_books_sales s LEFT JOIN saved_people p ON p.id = s.customer_person_id"""


def _cash_receipts(connection, agency_id: str, sale_ids: list[str]) -> dict[str, list[dict]]:
    """The active cash receipts of these sales with their notes, oldest first (shown on the entry)."""
    found: dict[str, list[dict]] = {}
    for row in connection.execute(text(
            "SELECT e.sale_id, e.entry_date, e.amount_minor, a.name AS account_name, e.description AS note"
            " FROM agency_books_entries e JOIN agency_books_accounts a ON a.id = e.account_id"
            " WHERE e.agency_id = :a AND e.sale_id = ANY(:ids) AND e.state = 'active' AND a.kind = 'cash'"
            " ORDER BY e.entry_date, e.created_at"), {"a": agency_id, "ids": sale_ids}).mappings():
        found.setdefault(row["sale_id"], []).append({k: row[k] for k in ("entry_date", "amount_minor", "account_name", "note")})
    return found


def _sale(row) -> dict:
    out = dict(row)
    out["trip_type"] = "return" if out.get("return_date") else "one_way"
    out["received_minor"] = int(out["received_minor"])
    out["due_minor"] = max(out["sale_minor"] - out["received_minor"], 0) if out["state"] == "active" else 0
    out["profit_minor"] = None if out["cost_minor"] is None else out["sale_minor"] - out["cost_minor"]
    return out


def sales(agency_id: str, *, date_from: date | None = None, date_to: date | None = None) -> list[dict]:
    where, params = ["s.agency_id = :a", "s.state = 'active'"], {"a": agency_id}
    _dates("s.sold_on", date_from, date_to, where, params)
    with _db() as connection:
        rows = connection.execute(text(_SALE_SELECT + " WHERE " + " AND ".join(where) + " ORDER BY s.sold_on DESC, s.number DESC"),
                                  params).mappings().all()
        cash = _cash_receipts(connection, agency_id, [row["id"] for row in rows])
    return [{**_sale(row), "cash_receipts": cash.get(row["id"], [])} for row in rows]


def sale(agency_id: str, sale_id: str) -> dict:
    with _db() as connection:
        row = connection.execute(text(_SALE_SELECT + " WHERE s.id = :i AND s.agency_id = :a"), {"i": sale_id, "a": agency_id}).mappings().one_or_none()
        cash = _cash_receipts(connection, agency_id, [sale_id])
    if row is None:
        raise Refused(404, "Ticket sale not found.", "not_found")
    return {**_sale(row), "cash_receipts": cash.get(sale_id, [])}


def dues(agency_id: str, *, date_from: date | None = None, date_to: date | None = None) -> list[dict]:
    """Sales not fully paid, longest outstanding first."""
    now = today()
    owing = [{**row, "days_outstanding": (now - row["sold_on"]).days} for row in sales(agency_id, date_from=date_from, date_to=date_to)
             if row["due_minor"] > 0]
    return sorted(owing, key=lambda row: (-row["days_outstanding"], row["number"]))


def _sale_values(connection, agency_id: str, values: dict) -> dict:
    out = dict(values)
    for field, limit, label in (("passenger_name", 200, "passenger name"), ("route", 200, "route"), ("airline", 120, "airline"),
                                ("pnr", 40, "PNR"), ("ticket_number", 120, "ticket number"), ("supplier_name", 120, "supplier"),
                                ("note", 500, "note")):
        out[field] = _clean(out.get(field), limit, label)
    if not out["passenger_name"]:
        raise Refused(422, "Enter the passenger's name.", "passenger_required")
    if not 1 <= out["passengers"] <= 100:
        raise Refused(422, "Enter the number of passengers.", "invalid_passengers")
    _past(out["sold_on"])
    trip = out.pop("trip_type", None) or ("return" if out.get("return_date") else "one_way")
    if trip == "one_way":
        out["return_date"] = None
    elif not out.get("return_date"):
        raise Refused(422, "Enter the return date, or choose One-way.", "return_date_required")
    elif out.get("travel_date") and out["return_date"] < out["travel_date"]:
        raise Refused(422, "The return date is before the travel date. Choose a return date on or after it.", "return_before_travel")
    _amount(out["sale_minor"])
    if out["cost_minor"] is not None:
        _amount(out["cost_minor"], zero=True)
    if out["customer_person_id"] and not connection.execute(
            text("SELECT 1 FROM saved_people WHERE id = :p AND owner_agency_id = :a"),
            {"p": out["customer_person_id"], "a": agency_id}).first():
        raise Refused(422, "Choose one of your customers.", "invalid_customer")
    return out


_SALE_FIELDS = ("sold_on", "passenger_name", "customer_person_id", "passengers", "route", "airline", "pnr", "ticket_number",
                "travel_date", "return_date", "supplier_name", "sale_minor", "cost_minor", "note")


def _lock_agency(connection, agency_id: str) -> None:
    """One writer at a time per agency: sale numbers and "not more than what's due" stay right."""
    connection.execute(text("SELECT pg_advisory_xact_lock(hashtextextended(:k, 443))"), {"k": agency_id})


def add_sale(agency_id: str, actor: str, values: dict, *, booking_reference: str | None, received_minor: int,
             account_id: str | None, cash_note: str | None = None, may_switch_on_cash: bool = False) -> str:
    """booking_reference must already be checked to be this agency's booking."""
    sale_id = str(uuid4())
    with _db() as connection:
        _lock_agency(connection, agency_id)
        values = _sale_values(connection, agency_id, values)
        if booking_reference and connection.execute(text(
                "SELECT 1 FROM agency_books_sales WHERE agency_id = :a AND booking_reference = :r AND state = 'active'"),
                {"a": agency_id, "r": booking_reference}).first():
            raise Refused(409, "This booking already has a ticket sale entry.", "booking_already_entered")
        if received_minor < 0 or received_minor > values["sale_minor"]:
            raise Refused(422, "The amount received can't be more than the sale price.", "over_received")
        number = connection.scalar(text("SELECT coalesce(max(number), 0) + 1 FROM agency_books_sales WHERE agency_id = :a"), {"a": agency_id})
        connection.execute(text(
            f"INSERT INTO agency_books_sales (id, agency_id, number, booking_reference, created_by_user_id, {', '.join(_SALE_FIELDS)})"
            f" VALUES (:id, :agency, :number, :booking, :actor, {', '.join(':' + f for f in _SALE_FIELDS)})"),
            {"id": sale_id, "agency": agency_id, "number": number, "booking": booking_reference, "actor": actor,
             **{f: values[f] for f in _SALE_FIELDS}})
        if received_minor:
            if not account_id:
                raise Refused(422, "Choose the account the money went into.", "invalid_account")
            account_id, cash = _receiving_account(connection, agency_id, actor, account_id, may_switch_on_cash)
            _insert_entry(connection, agency_id, actor, kind="sale_receipt", account_id=account_id, amount_minor=received_minor,
                          entry_date=values["sold_on"], description=_clean(cash_note, 200, "cash note") if cash else None, sale_id=sale_id)
    return sale_id


def _locked_sale(connection, agency_id: str, sale_id: str):
    _lock_agency(connection, agency_id)
    row = connection.execute(text(_SALE_SELECT + " WHERE s.id = :i AND s.agency_id = :a"), {"i": sale_id, "a": agency_id}).mappings().one_or_none()
    if row is None:
        raise Refused(404, "Ticket sale not found.", "not_found")
    if row["state"] != "active":
        raise Refused(409, "This ticket sale is voided.", "voided")
    return row


def update_sale(agency_id: str, sale_id: str, values: dict) -> None:
    with _db() as connection:
        row = _locked_sale(connection, agency_id, sale_id)
        values = _sale_values(connection, agency_id, values)
        if values["sale_minor"] < row["received_minor"]:
            raise Refused(422, "The sale price can't be less than what has been received.", "below_received")
        connection.execute(text(f"UPDATE agency_books_sales SET {', '.join(f'{f} = :{f}' for f in _SALE_FIELDS)},"
                                " updated_at = clock_timestamp() WHERE id = :id"), {"id": sale_id, **{f: values[f] for f in _SALE_FIELDS}})


def receive(agency_id: str, actor: str, sale_id: str, *, amount_minor: int, account_id: str, received_on: date, note: str | None,
            may_switch_on_cash: bool = False) -> None:
    with _db() as connection:
        row = _locked_sale(connection, agency_id, sale_id)
        if amount_minor > row["sale_minor"] - row["received_minor"]:
            raise Refused(422, "That is more than what's due on this sale.", "over_received")
        account_id, _ = _receiving_account(connection, agency_id, actor, account_id, may_switch_on_cash)
        _insert_entry(connection, agency_id, actor, kind="sale_receipt", account_id=account_id, amount_minor=amount_minor,
                      entry_date=received_on, description=_clean(note, 500, "note"), sale_id=sale_id)


def void_sale(agency_id: str, sale_id: str, reason: str) -> None:
    """The sale and the payments recorded on it stop counting."""
    reason = _reason(reason)
    with _db() as connection:
        _locked_sale(connection, agency_id, sale_id)
        connection.execute(text("UPDATE agency_books_sales SET state = 'voided', void_reason = :r, updated_at = clock_timestamp()"
                                " WHERE id = :i"), {"r": reason, "i": sale_id})
        connection.execute(text("UPDATE agency_books_entries SET state = 'voided', void_reason = :r, updated_at = clock_timestamp()"
                                " WHERE sale_id = :i AND state = 'active'"), {"r": reason, "i": sale_id})


def entered_bookings(agency_id: str) -> set[str]:
    with _db() as connection:
        return set(connection.execute(text(
            "SELECT booking_reference FROM agency_books_sales WHERE agency_id = :a AND state = 'active' AND booking_reference IS NOT NULL"),
            {"a": agency_id}).scalars())
