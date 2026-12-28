"""Who pays a reissue, void or penalty charge (travelian#495, migration 0074): whoever the ticket was issued for.

- An agency's ticket: the amount comes out of that agency's wallet.
- A customer's ticket: the amount is added to what the customer owes (Customer Dues).
- Travelian's own ticket (no agency and no customer): Travelian bears it, a cost against profit.

The payer is read from the booking or Ticket Sale Entry here, never taken from the page. servicing_charges is append-only; a
correction (a negative amount) returns only what was passed on, to whoever it was passed to. Before migration 0074, booking
charges are recorded as before (supplier charge only) and nothing is passed on; entries can't take charges.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from uuid import uuid4

from sqlalchemy import text

from app.db import agencies, finance

TYPES = finance.SERVICING_SOURCES
TYPE_LABEL = {"reissue": "Reissue", "void": "Void", "penalty": "Penalty"}
Refused = finance.FinanceRefused


def available(connection) -> bool:
    return bool(connection.scalar(text("SELECT to_regclass('servicing_charges') IS NOT NULL")))


@dataclass(frozen=True)
class Payer:
    kind: str  # travelian | agency | customer
    agency_id: str | None = None
    name: str | None = None


TRAVELIAN = Payer("travelian")

_BOOKING_AGENCY = ("COALESCE(b.agency_id, (SELECT x.agency_id FROM agency_cognito_assignments x"
                   " WHERE b.agency_id IS NULL AND x.user_id = b.created_by_user_id LIMIT 1))")


def booking_agency_id(connection, reference: str) -> str | None:
    return connection.scalar(text(f"SELECT {_BOOKING_AGENCY} FROM bookings b WHERE upper(b.reference) = upper(:r)"), {"r": reference.strip()})


def booking_payer(connection, booking_id: str) -> Payer:
    """An agency's booking (or one made by an agency user): the agency. Otherwise the booking's customer. Otherwise Travelian."""
    row = connection.execute(text(
        f"SELECT o.agency_id, a.name AS agency_name, c.booking_id IS NOT NULL AS has_customer,"
        " NULLIF(TRIM(CONCAT(c.first_name, ' ', c.last_name)), '') AS customer_name"
        f" FROM (SELECT b.id, {_BOOKING_AGENCY} AS agency_id FROM bookings b WHERE b.id = :b) o"
        " LEFT JOIN agencies a ON a.id = o.agency_id LEFT JOIN booking_customers c ON c.booking_id = o.id"), {"b": booking_id}).mappings().one()
    if row["agency_id"]:
        return Payer("agency", row["agency_id"], row["agency_name"])
    if row["has_customer"]:
        return Payer("customer", name=row["customer_name"])
    return TRAVELIAN


def entry_payer(connection, channel: str, agency_id: str | None, passenger_name: str | None) -> Payer:
    """A Ticket Sale Entry sold to a B2B partner: that agency. Every other entry has a customer."""
    if channel == "b2b" and agency_id:
        return Payer("agency", agency_id, connection.scalar(text("SELECT name FROM agencies WHERE id = :a"), {"a": agency_id}))
    return Payer("customer", name=passenger_name)


@dataclass(frozen=True)
class Charge:
    id: str
    booking_id: str | None
    ticket_sale_id: str | None
    supplier_charge_id: str | None
    charge_type: str
    amount_minor: int
    payer: str
    passed_on_minor: int
    agency_id: str | None
    agency_name: str | None
    supplier_reference: str | None
    reason: str
    recorded_at: datetime


_SELECT = "SELECT s.*, a.name AS agency_name FROM servicing_charges s LEFT JOIN agencies a ON a.id = s.agency_id"


def _charge(r) -> Charge:
    return Charge(r["id"], r["booking_id"], r["ticket_sale_id"], r["supplier_charge_id"], r["charge_type"], r["amount_minor"], r["payer"],
                  r["passed_on_minor"], r["agency_id"], r["agency_name"], r["supplier_reference"], r["reason"], r["recorded_at"])


def for_booking(connection, booking_id: str) -> list[Charge]:
    if not available(connection):
        return []
    return [_charge(r) for r in connection.execute(text(_SELECT + " WHERE s.booking_id = :b ORDER BY s.recorded_at, s.id"),
                                                   {"b": booking_id}).mappings().all()]


def for_entries(connection, sale_ids: list[str]) -> dict[str, list[Charge]]:
    """{entry id: its charges, with those of the entries it corrected}: a correction keeps them."""
    if not sale_ids or not available(connection):
        return {}
    rows = connection.execute(text(
        "WITH RECURSIVE chain(head, id) AS (SELECT id, id FROM ticket_sale_entries WHERE id = ANY(:ids)"
        " UNION SELECT c.head, t.corrects_sale_id FROM chain c JOIN ticket_sale_entries t ON t.id = c.id WHERE t.corrects_sale_id IS NOT NULL)"
        " SELECT c.head, s.*, a.name AS agency_name FROM chain c JOIN servicing_charges s ON s.ticket_sale_id = c.id"
        " LEFT JOIN agencies a ON a.id = s.agency_id ORDER BY s.recorded_at, s.id"), {"ids": sale_ids}).mappings().all()
    out: dict[str, list[Charge]] = {}
    for r in rows:
        out.setdefault(r["head"], []).append(_charge(r))
    return out


def charged_to_customer(charges: list[Charge]) -> int:
    return sum(c.passed_on_minor for c in charges if c.payer == "customer")


def borne_by_travelian(charges: list[Charge]) -> int:
    return sum(c.amount_minor - c.passed_on_minor for c in charges)


def booking_charged_to_customer(connection, booking_id: str) -> int:
    return charged_to_customer(for_booking(connection, booking_id))


def customer_position(reference: str) -> tuple[int, int]:
    """(charges the booking's customer owes, refunds already paid to them) for one booking, by its reference."""
    with agencies.application_engine().begin() as connection:
        if not available(connection):
            return 0, 0
        booking_id = connection.scalar(text("SELECT id FROM bookings WHERE reference = :r"), {"r": reference})
        charged = booking_charged_to_customer(connection, booking_id)
        refunded = 0 if not charged else connection.scalar(
            text("SELECT COALESCE(SUM(amount_minor), 0)::bigint FROM refunds WHERE booking_id = :b AND status = 'paid'"), {"b": booking_id})
    return charged, refunded


def booking_due(*, total_minor: int, paid_minor: int, accepted_minor: int, charged_minor: int, refunded_minor: int,
                open_booking: bool, imported: bool) -> int:
    """What the customer still owes. A closed (cancelled, expired) or imported booking owes no fare, only the charges, less
    what of their money is still held (an imported booking's fare counts as settled)."""
    if open_booking and not imported:
        return max(total_minor + charged_minor - paid_minor - accepted_minor, 0)
    held = paid_minor - refunded_minor - (total_minor if imported and open_booking else 0)
    return max(charged_minor - max(held, 0), 0)


def _split(charges: list[Charge], charge_type: str, amount_minor: int, payer: Payer) -> tuple[Payer, int]:
    """(who the money moves to or from, how much of amount_minor is passed on). A correction returns only what was passed on."""
    if amount_minor > 0:
        return (payer, 0 if payer.kind == "travelian" else amount_minor)
    passed: dict[tuple[str, str | None], int] = {}
    names: dict[tuple[str, str | None], str | None] = {}
    for c in charges:
        if c.charge_type == charge_type and c.payer != "travelian":
            key = (c.payer, c.agency_id)
            passed[key] = passed.get(key, 0) + c.passed_on_minor
            names[key] = c.agency_name
    open_keys = [k for k, v in passed.items() if v > 0]
    if not open_keys:
        return (TRAVELIAN, 0)
    key = (payer.kind, payer.agency_id) if (payer.kind, payer.agency_id) in open_keys else open_keys[0]
    return (Payer(key[0], key[1], names[key] or payer.name), -min(-amount_minor, passed[key]))


def _insert(connection, actor: finance.Actor, *, booking_id: str | None, ticket_sale_id: str | None, supplier_charge_id: str | None,
            charge_type: str, amount_minor: int, payer: Payer, passed_on_minor: int, reference: str, supplier_id: str | None,
            supplier_reference: str | None, reason: str) -> str:
    """One servicing_charges row, moving the agency's wallet when the agency pays. Raises (nothing saved) if it can't."""
    from app.db import agency_wallets

    wallet_entry_id = None
    payer_kind = payer.kind if passed_on_minor else "travelian"
    if payer_kind == "agency":
        label = TYPE_LABEL[charge_type]
        booking_or_sale = f"booking {reference}" if booking_id else f"ticket sale {reference}"
        # The agency reads this on its wallet statement: no staff reason and nothing about the supplier.
        wallet_entry_id = agency_wallets.charge_servicing(
            connection, actor, payer.agency_id, amount_minor=passed_on_minor, reference=reference,
            reason=f"{label} charge{'' if passed_on_minor > 0 else ' returned'}: {booking_or_sale}")
    charge_id = str(uuid4())
    connection.execute(text(
        "INSERT INTO servicing_charges (id, booking_id, ticket_sale_id, supplier_charge_id, charge_type, amount_minor, payer, passed_on_minor,"
        " agency_id, wallet_entry_id, supplier_id, supplier_reference, reason, recorded_by_user_id)"
        " VALUES (:id, :b, :t, :sc, :ty, :a, :payer, :p, :ag, :w, :sup, :sref, :reason, :u)"),
        {"id": charge_id, "b": booking_id, "t": ticket_sale_id, "sc": supplier_charge_id, "ty": charge_type, "a": amount_minor, "payer": payer_kind,
         "p": passed_on_minor, "ag": payer.agency_id if payer_kind == "agency" else None, "w": wallet_entry_id, "sup": supplier_id,
         "sref": supplier_reference, "reason": reason, "u": actor.user_id})
    return charge_id


def _rupees(minor: int) -> str:
    return f"Rs {minor / 100:,.0f}" if minor % 100 == 0 else f"Rs {minor / 100:,.2f}"


def describe(connection, payer: Payer, *, supplier_name: str | None = None) -> tuple[str, str]:
    """(who pays a charge entered now, what a minus amount does): the screen shows these before saving."""
    from app.db import agency_wallets

    supplier = f" It is also taken from {supplier_name}'s balance." if supplier_name else ""
    if not available(connection):
        who = f"{payer.name or 'The customer'} should pay this" if payer.kind != "travelian" else "Travelian pays this"
        later = ": passing it on needs database update 0074, so for now nothing is charged to anyone and it is Travelian's cost."
        return (who + (later if payer.kind != "travelian" else ".") + supplier, "A minus amount only lowers Travelian's cost.")
    if payer.kind == "agency":
        balance = ""
        if agency_wallets.available(connection):
            total = agency_wallets.wallet(connection, payer.agency_id).balance_minor
            free = agency_wallets.available_balance(connection, payer.agency_id)
            held = f", {_rupees(free)} not set aside for held bookings" if free < total else ""
            balance = f" (balance {_rupees(total)}{held})"
        return (f"{payer.name} (agency) pays: the amount is taken from its wallet{balance}.{supplier}",
                "A minus amount goes back to the wallet, up to what was taken from it.")
    if payer.kind == "customer":
        return (f"{payer.name or 'The customer'} (customer) pays: the amount is added to what they owe (Customer Dues).{supplier}",
                "A minus amount is taken off what they owe, up to what was added.")
    return (f"Travelian pays: the amount is Travelian's cost. No customer or agency is charged.{supplier}",
            "A minus amount lowers Travelian's cost.")


@dataclass(frozen=True)
class BookingPayerInfo:
    payer: Payer
    note: str
    correction_note: str


def booking_payer_info(booking_id: str) -> BookingPayerInfo:
    with agencies.application_engine().begin() as connection:
        payer = booking_payer(connection, booking_id)
        return BookingPayerInfo(payer, *describe(connection, payer))


def record_for_booking(connection, actor: finance.Actor, *, booking_id: str, reference: str, currency: str, supplier_charge_id: str,
                       charge_type: str, amount_minor: int, reason: str, supplier_reference: str | None) -> tuple[str, int]:
    """Pass a booking's charge on to whoever the ticket was issued for. Returns (payer, amount passed on)."""
    payer, passed = _split(for_booking(connection, booking_id), charge_type, amount_minor, booking_payer(connection, booking_id))
    if passed and currency != "PKR":
        raise Refused(409, "Only Rs bookings can be charged to a customer or agency. Nothing was saved.", "currency")
    _insert(connection, actor, booking_id=booking_id, ticket_sale_id=None, supplier_charge_id=supplier_charge_id, charge_type=charge_type,
            amount_minor=amount_minor, payer=payer, passed_on_minor=passed, reference=reference, supplier_id=None,
            supplier_reference=supplier_reference, reason=reason)
    return (payer.kind if passed else "travelian"), passed


@dataclass(frozen=True)
class EntryServicing:
    number: int
    charges: list[Charge]
    payer: Payer
    can_record: bool
    #: The supplier whose balance a new charge is taken from (None: this ticket wasn't paid from a balance).
    supplier_name: str | None
    note: str
    correction_note: str


def _entry(connection, sale_id: str, *, lock: bool = False):
    row = connection.execute(text(
        "SELECT id, number, channel, agency_id, passenger_name, state, ticket_status, supplier_id, supplier_payment FROM ticket_sale_entries"
        " WHERE id = :id" + (" FOR UPDATE" if lock else "")), {"id": sale_id}).mappings().one_or_none()
    if row is None or row["state"] == "deleted":
        raise Refused(404, "Ticket sale not found.", "not_found")
    return row


def _takes_charges(row) -> bool:
    return row["state"] == "confirmed" and row["ticket_status"] != "on_hold"


def _balance_supplier(connection, row) -> str | None:
    """The supplier a new charge is deducted from: only when this ticket itself was paid from that supplier's balance."""
    return row["supplier_id"] if row["supplier_id"] and (row["supplier_payment"] or "balance") == "balance" else None


def entry_servicing(sale_id: str, *, supplier_names: bool) -> EntryServicing | None:
    """None before migration 0074 (entries have nowhere to keep charges yet)."""
    with agencies.application_engine().begin() as connection:
        if not available(connection):
            return None
        row = _entry(connection, sale_id)
        supplier_id = _balance_supplier(connection, row)
        name = connection.scalar(text("SELECT name FROM suppliers WHERE id = :s"), {"s": supplier_id}) if supplier_id else None
        payer = entry_payer(connection, row["channel"], row["agency_id"], row["passenger_name"])
        shown = (name if supplier_names else "the supplier") if supplier_id else None
        return EntryServicing(row["number"], for_entries(connection, [sale_id]).get(sale_id, []), payer, _takes_charges(row), name,
                              *describe(connection, payer, supplier_name=shown))


def add_entry_charge(sale_id: str, actor: finance.Actor, *, charge_type: str, amount_minor: int, reason: str,
                     supplier_reference: str | None = None) -> None:
    """A reissue, void or penalty charge on a confirmed, ticketed Ticket Sale Entry. The entry itself is not changed."""
    from app.db import supplier_ledger as ledger

    reason = (reason or "").strip()
    if amount_minor == 0:
        raise Refused(422, "Enter an amount other than zero.", "invalid_amount")
    if not reason:
        raise Refused(422, "Say why this charge is recorded.", "reason_required")
    if charge_type not in TYPES:
        raise Refused(422, "Choose reissue, void or penalty.", "invalid_type")
    with agencies.application_engine().begin() as connection:
        if not available(connection):
            raise Refused(503, "Charges on ticket sales need the latest Finance update on the server (migration 0074).", "not_migrated")
        row = _entry(connection, sale_id, lock=True)
        if not _takes_charges(row):
            raise Refused(409, "Only a confirmed, ticketed entry can take a reissue, void or penalty charge.", "not_chargeable")
        charges = for_entries(connection, [sale_id]).get(sale_id, [])
        recorded = [c for c in charges if c.charge_type == charge_type]
        if sum(c.amount_minor for c in recorded) + amount_minor < 0:
            raise Refused(409, f"The {charge_type} charges on this entry can't go below zero.", "below_zero")
        if amount_minor > 0:
            supplier_id = _balance_supplier(connection, row)
        else:  # give back to the balance the charge came from, even if the entry's supplier was corrected since
            supplier_id = connection.scalar(text(
                "SELECT supplier_id FROM servicing_charges WHERE id = ANY(:ids) AND supplier_id IS NOT NULL AND amount_minor > 0"
                " ORDER BY recorded_at DESC LIMIT 1"), {"ids": [c.id for c in recorded]})
        if supplier_id:
            ledger.lock(connection, supplier_id)
            if amount_minor > 0:
                ledger.covers(connection, supplier_id, amount_minor, what="This charge")  # D52, as for the sale itself
        payer, passed = _split(charges, charge_type, amount_minor, entry_payer(connection, row["channel"], row["agency_id"], row["passenger_name"]))
        charge_id = _insert(connection, actor, booking_id=None, ticket_sale_id=sale_id, supplier_charge_id=None, charge_type=charge_type,
                            amount_minor=amount_minor, payer=payer, passed_on_minor=passed, reference=f"TSE-{row['number']}",
                            supplier_id=supplier_id, supplier_reference=(supplier_reference or "").strip() or None, reason=reason)
        finance.audit(connection, actor, "ticket_sale_charge_recorded", "ticket_sale", sale_id, reason=reason,
                      after={"charge_id": charge_id, "charge_type": charge_type, "amount_minor": amount_minor,
                             "payer": payer.kind if passed else "travelian", "passed_on_minor": passed})
