"""Airline ticket-name rules (Zaibi41/travelian#333): how a passenger with one name on the passport is written on an
airline's ticket. One row per airline (IATA code), with the source of the rule and the date it was checked. An airline
without a row has no rule: booking stops and staff confirm with the airline or supplier first."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date, datetime

from sqlalchemy import text

from app.db import agencies


@dataclass(frozen=True)
class Rule:
    airline_code: str
    airline_name: str
    filler: str  # FNU: the passport name is the surname, FNU the given name. LNU: the passport name is the given name, LNU the surname.
    source: str
    checked_on: date
    updated_at: datetime | None = None


_COLUMNS = "airline_code, airline_name, filler, source, checked_on, updated_at"


def list_rules() -> list[Rule]:
    with agencies.application_engine().begin() as connection:
        rows = connection.execute(text(f"SELECT {_COLUMNS} FROM airline_ticket_name_rules ORDER BY airline_name, airline_code")).mappings().all()
    return [Rule(**row) for row in rows]


def rules_for(codes: list[str]) -> dict[str, Rule]:
    if not codes:
        return {}
    with agencies.application_engine().begin() as connection:
        rows = connection.execute(text(f"SELECT {_COLUMNS} FROM airline_ticket_name_rules WHERE airline_code = ANY(:codes)"),
                                  {"codes": [code.upper() for code in codes]}).mappings().all()
    return {row["airline_code"]: Rule(**row) for row in rows}


def save_rule(actor: str | None, airline_code: str, airline_name: str, filler: str, source: str, checked_on: date) -> Rule:
    """Add the airline's rule, or replace it (an edit)."""
    with agencies.application_engine().begin() as connection:
        row = connection.execute(
            text("INSERT INTO airline_ticket_name_rules (airline_code, airline_name, filler, source, checked_on, updated_by_user_id)"
                 " VALUES (:c, :n, :f, :s, :d, :u) ON CONFLICT (airline_code) DO UPDATE SET airline_name = :n, filler = :f, source = :s,"
                 f" checked_on = :d, updated_by_user_id = :u, updated_at = now() RETURNING {_COLUMNS}"),
            {"c": airline_code.upper(), "n": airline_name, "f": filler, "s": source, "d": checked_on, "u": actor}).mappings().one()
    return Rule(**row)


def delete_rule(airline_code: str) -> bool:
    with agencies.application_engine().begin() as connection:
        return bool(connection.execute(text("DELETE FROM airline_ticket_name_rules WHERE airline_code = :c"), {"c": airline_code.upper()}).rowcount)
