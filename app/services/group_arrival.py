"""A group flight's arrival date, moved on a day when the one given cannot be.

A supplier can give the departure date as the arrival date of an overnight flight (21:20 -> 01:35 the same day). Times
are local at each airport, so the two are compared as instants with each airport's time zone. Only an arrival that is
not after its departure is moved, by one day. Anything missing or unreadable (date, time, time zone), a missing arrival
date included, is left exactly as sent.
"""

from __future__ import annotations

import re
from datetime import date, datetime, time, timedelta

from app.schemas.group_ticketing import GroupInventory, GroupLeg, GroupTicket
from app.services.pnr_converter import _zone

_CLOCK = re.compile(r"([01]\d|2[0-3]):[0-5]\d(:[0-5]\d)?")


def _instant(day: date, clock: str | None, airport: str | None) -> datetime | None:
    """The moment a local date and 'HH:MM' name at an airport; None when the time or the time zone is unknown."""
    zone = _zone((airport or "").strip().upper())
    text = (clock or "").strip()
    return datetime.combine(day, time.fromisoformat(text), zone) if zone and _CLOCK.fullmatch(text) else None


def _leg(leg: GroupLeg) -> GroupLeg:
    try:
        leaves_on = date.fromisoformat((leg.departure_date or "")[:10])
        lands_on = date.fromisoformat((leg.arrival_date or "")[:10])
    except ValueError:
        return leg
    leaves = _instant(leaves_on, leg.departure_time, leg.origin)
    lands = _instant(lands_on, leg.arrival_time, leg.destination)
    if leaves is None or lands is None or lands > leaves:
        return leg
    next_day = lands_on + timedelta(days=1)
    if _instant(next_day, leg.arrival_time, leg.destination) <= leaves:  # one day doesn't explain it: not ours to guess
        return leg
    return leg.model_copy(update={"arrival_date": next_day.isoformat()})


def _ticket(ticket: GroupTicket) -> GroupTicket:
    # A copy with new legs only: subparts, and so the ticket's id, stay as the supplier sent them.
    return ticket.model_copy(update={"legs": [_leg(leg) for leg in ticket.legs]})


def correct_arrival_dates(groups: list[GroupInventory]) -> list[GroupInventory]:
    return [group.model_copy(update={"tickets": [_ticket(ticket) for ticket in group.tickets]}) for group in groups]
