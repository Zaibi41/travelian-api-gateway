"""Each ticket's number, issue time and who issued it (gateway#94), and the Bookings search by ticket number, passenger name
or phone.

Booking travelers carry their own issue time and issuer (migration 0087). Ticket Sale Entries ("TSE-N") keep one issue date
on the entry and record nobody as the issuer."""

from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import datetime

from sqlalchemy import text

from app.db import agencies

_NAME = "coalesce(nullif(u.display_name, ''), u.email)"


@dataclass(frozen=True)
class Ticket:
    position: int
    number: str | None
    issued_at: datetime | None
    issued_by_user_id: str | None
    issued_by: str | None


def stamp_issued(connection, booking_id: str, actor: str, action: str) -> None:
    """The booking was just recorded as issued: give every traveler without an issue time the time and the issuer. A ticket found
    or confirmed by a later check was issued by whoever started issuing it, not by whoever checked."""
    started = None
    if action != "issuance_issued":
        started = connection.execute(text("SELECT actor_user_id, created_at FROM booking_events WHERE booking_id = :b AND action = 'issuance_started'"
                                          " ORDER BY created_at DESC, id DESC LIMIT 1"), {"b": booking_id}).one_or_none()
    connection.execute(text("UPDATE booking_travelers SET ticket_issued_at = coalesce(:at, clock_timestamp()), ticket_issued_by_user_id = :u"
                            " WHERE booking_id = :b AND ticket_issued_at IS NULL"),
                       {"at": started.created_at if started else None, "u": started.actor_user_id if started else actor, "b": booking_id})


def stamp_number(connection, booking_id: str, position: int, number: str | None, actor: str) -> None:
    """Staff recorded or cleared one traveler's ticket number. Correcting a number keeps the first issue time and issuer."""
    keep = "ticket_issued_at = coalesce(ticket_issued_at, clock_timestamp()), ticket_issued_by_user_id = coalesce(ticket_issued_by_user_id, :u)"
    clear = "ticket_issued_at = NULL, ticket_issued_by_user_id = NULL"
    connection.execute(text(f"UPDATE booking_travelers SET {keep if number else clear} WHERE booking_id = :b AND position = :p"),
                       {"b": booking_id, "p": position, **({"u": actor} if number else {})})


def read(reference: str | None = None) -> dict[str, list[Ticket]]:
    """Tickets by booking reference, in traveler order. reference: that booking only (no Ticket Sale Entries)."""
    query = (f"SELECT b.reference, t.position, t.ticket_number, t.ticket_issued_at, t.ticket_issued_by_user_id, {_NAME} AS issued_by"
             " FROM booking_travelers t JOIN bookings b ON b.id = t.booking_id LEFT JOIN users u ON u.id = t.ticket_issued_by_user_id"
             " WHERE (t.ticket_number IS NOT NULL OR t.ticket_issued_at IS NOT NULL)")
    if reference is not None:
        query += " AND b.reference = :r"
    else:
        query += (" UNION ALL SELECT 'TSE-' || e.number, p.position, p.ticket_number,"
                  " CASE WHEN e.ticket_status = 'issued' THEN e.issued_at END, NULL, NULL"
                  " FROM ticket_sale_passengers p JOIN ticket_sale_entries e ON e.id = p.sale_id"
                  " WHERE e.state IN ('pending', 'confirmed') AND (p.ticket_number IS NOT NULL OR e.ticket_status = 'issued')")
    found: dict[str, list[Ticket]] = {}
    with agencies.application_engine().begin() as connection:
        for row in connection.execute(text(query + " ORDER BY 1, 2"), {"r": reference} if reference is not None else {}).all():
            found.setdefault(row[0], []).append(Ticket(*row[1:]))
    return found


def search(q: str) -> set[str]:
    """References of the bookings and Ticket Sale Entries with a matching ticket number, passenger name or phone. q: lower-case.
    Ticket numbers match without spaces and dashes; phones match the local (0300...) or international (+92 300...) form."""
    name = " ".join(q.split())
    ticket = re.sub(r"[^a-z0-9]", "", q)
    ticket = ticket if len(ticket) >= 4 and any(c.isdigit() for c in ticket) else None
    phone = None
    if re.fullmatch(r"[\d\s+()-]+", q):
        digits = re.sub(r"\D", "", q).removeprefix("00").lstrip("0")
        phone = digits if len(digits) >= 4 else None
    number = "strpos(regexp_replace(lower({0}), '[^a-z0-9]', '', 'g'), CAST(:t AS text)) > 0"
    named = "strpos(lower(regexp_replace({0}, '\\s+', ' ', 'g')), :n) > 0"
    digits_of = "strpos(regexp_replace({0}, '\\D', '', 'g'), CAST(:p AS text)) > 0"
    person = "concat_ws(' ', nullif(t.first_name, ''), nullif(t.last_name, ''))"
    sale = "SELECT 'TSE-' || e.number FROM ticket_sale_entries e"
    queries = [
        f"SELECT b.reference FROM booking_travelers t JOIN bookings b ON b.id = t.booking_id WHERE {named.format(person)}"
        + (f" OR {number.format('t.ticket_number')}" if ticket else ""),
        f"{sale} WHERE {named.format('e.passenger_name')}",
        f"{sale} JOIN ticket_sale_passengers t ON t.sale_id = e.id WHERE {named.format('t.name')}"
        + (f" OR {number.format('t.ticket_number')}" if ticket else ""),
    ]
    if phone:
        queries += [
            f"SELECT b.reference FROM booking_customers c JOIN bookings b ON b.id = c.booking_id WHERE {digits_of.format('c.phone_code || c.phone')}",
            f"{sale} JOIN saved_people s ON s.id = e.customer_person_id WHERE {digits_of.format('s.phone_normalized')}",
        ]
    with agencies.application_engine().begin() as connection:
        return set(connection.execute(text(" UNION ".join(queries)), {"n": name, "t": ticket, "p": phone}).scalars())
