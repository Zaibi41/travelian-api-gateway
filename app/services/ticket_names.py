"""Ticket names for passengers with one name on the passport (Zaibi41/travelian#333).

The saved person keeps the passport name as it is. The ticket name is made when booking, from the rule of each airline on
the journey (app.db.ticket_name_rules): FNU puts the passport name as the surname and FNU as the given name
(Aqsa -> AQSA/FNU), LNU puts it as the given name and LNU as the surname. The father's or husband's name is never used.
An airline without a rule, or airlines whose rules give different names, stop the booking: staff confirm with the airline
or supplier first."""

from __future__ import annotations

from dataclasses import dataclass, field

from app.db import ticket_name_rules
from app.db.ticket_name_rules import Rule

#: Airports in the United Arab Emirates (static geography). A single-name passenger arriving or connecting there gets a warning.
UAE_AIRPORTS = frozenset({"DXB", "AUH", "SHJ", "DWC", "RKT", "AAN", "FJR", "XNB", "DHF", "AZI", "NHD"})
UAE_WARNING = ("Single-name passenger travelling to the UAE: the UAE may refuse boarding or entry for a passport with only one name. "
               "Check with the airline before booking.")
TITLE_TEXT = {"MR": "MR", "MRS": "MRS", "MISS": "MISS", "MASTER": "MSTR"}


def ticket_pair(rule: Rule, passport_name: str) -> tuple[str, str]:
    """(first name, last name) as written on the ticket for this airline."""
    name = " ".join(passport_name.split()).upper()
    return ("FNU", name) if rule.filler == "FNU" else (name, "LNU")


def ticket_text(first: str, last: str, title: str | None) -> str:
    """SURNAME/GIVEN TITLE, e.g. AQSA/FNU MISS."""
    return f"{last}/{first}" + (f" {TITLE_TEXT.get(title, title)}" if title else "")


def airlines_of(refs) -> list[str]:
    """The airlines on the journey, in flight order, each once (the marketing carrier of every flight, connections included)."""
    codes: list[str] = []
    for ref in refs:
        code = ((getattr(ref, "segment", None) or {}).get("airline_code") or "").upper()
        if code and code not in codes:
            codes.append(code)
    return codes


def uae_trip(request, refs) -> bool:
    """Any flight arrives in the UAE (the destination or a connection)."""
    arrivals = {((getattr(ref, "segment", None) or {}).get("destination") or "").upper() for ref in refs}
    arrivals |= {leg.destination.upper() for leg in request.trip_legs()}
    return bool(arrivals & UAE_AIRPORTS)


@dataclass
class AirlineName:
    airline_code: str
    airline_name: str | None
    rule_found: bool
    first_name: str | None = None
    last_name: str | None = None
    ticket_name: str | None = None
    source: str | None = None
    checked_on: object = None


@dataclass
class PassengerName:
    position: int
    passport_name: str
    title: str | None
    airlines: list[AirlineName] = field(default_factory=list)
    status: str = "ok"  # ok | no_rule | differs
    first_name: str | None = None
    last_name: str | None = None
    ticket_name: str | None = None
    message: str | None = None


def evaluate(position: int, passport_name: str, title: str | None, airlines: list[str], rules: dict[str, Rule]) -> PassengerName:
    result = PassengerName(position, passport_name, title)
    pairs = set()
    for code in airlines:
        rule = rules.get(code)
        if rule is None:
            result.airlines.append(AirlineName(code, None, False))
            continue
        first, last = ticket_pair(rule, passport_name)
        pairs.add((first, last))
        result.airlines.append(AirlineName(code, rule.airline_name, True, first, last, ticket_text(first, last, title), rule.source, rule.checked_on))
    missing = [a.airline_code for a in result.airlines if not a.rule_found]
    if not airlines:
        result.status, result.message = "no_rule", "The airline of this flight isn't known. Confirm the ticket name with the airline or supplier."
    elif missing:
        result.status = "no_rule"
        result.message = (f"No ticket-name rule for {', '.join(missing)}. Confirm how the airline writes a name with only one part with the airline "
                          "or supplier, then add the rule before booking.")
    elif len(pairs) > 1:
        result.status = "differs"
        result.message = ("These airlines write this name differently, and one booking can carry one name. "
                          "Confirm with the airlines or the supplier before booking.")
    else:
        (result.first_name, result.last_name), = pairs
        result.ticket_name = ticket_text(result.first_name, result.last_name, title)
    return result


def for_passengers(singles: list[tuple[int, str, str | None]], airlines: list[str]) -> list[PassengerName]:
    """singles: (position, passport name, title). Reads the airlines' rules from the database."""
    rules = ticket_name_rules.rules_for(airlines)
    return [evaluate(position, name, title, airlines, rules) for position, name, title in singles]
