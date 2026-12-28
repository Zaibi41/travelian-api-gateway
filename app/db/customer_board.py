"""Customer board cards (migrations 0075 and 0080, travelian#474). Every read and write is scoped to one owner: an agency, or
Travelian's own (agency_id None). Another owner's card, saved customer or quotation is the same as none."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date, datetime
from uuid import uuid4

from sqlalchemy import text

from app.db import agencies

#: The most cards one board returns (newest changes first).
LIMIT = 500
_FIELDS = ("customer_name", "phone", "email", "person_id", "quotation_id", "stage", "follow_up_on", "note", "pnr", "ticket_by",
           "ticket_remind_hours")
#: The reminder goes to this long before the limit when none is chosen.
REMIND_HOURS = 24
_SELECT = ("SELECT id, agency_id, customer_name, phone, email, person_id, quotation_id, stage, follow_up_on, note, created_at, updated_at,"
           " pnr, ticket_by, ticket_remind_hours"
           " FROM customer_board_cards")
_SCOPE = "agency_id IS NOT DISTINCT FROM :agency"
#: An open card (alias c) whose author (alias u) may still be told about it.
_REMINDABLE = (" u.id = c.created_by_user_id AND u.active AND u.email IS NOT NULL AND c.stage NOT IN ('won', 'lost')"
               " AND (c.agency_id IS NULL OR EXISTS (SELECT 1 FROM agency_cognito_assignments x JOIN agencies a ON a.id = x.agency_id"
               "      WHERE x.user_id = u.id AND x.agency_id = c.agency_id AND a.status = 'active'))")


@dataclass(frozen=True)
class Card:
    id: str
    agency_id: str | None
    customer_name: str
    phone: str | None
    email: str | None
    person_id: str | None
    quotation_id: str | None
    stage: str
    follow_up_on: date | None
    note: str | None
    created_at: datetime
    updated_at: datetime
    pnr: str | None = None
    ticket_by: datetime | None = None
    ticket_remind_hours: int | None = None


class LinkRefused(Exception):
    def __init__(self, message: str):
        super().__init__(message)
        self.message = message


def _check_links(connection, agency_id: str | None, values: dict) -> None:
    if values.get("person_id") and not connection.scalar(
            text("SELECT 1 FROM saved_people WHERE id = :id AND owner_agency_id IS NOT DISTINCT FROM :agency"),
            {"id": values["person_id"], "agency": agency_id}):
        raise LinkRefused("That saved customer wasn't found. Choose the customer again.")
    if values.get("quotation_id") and not connection.scalar(
            text(f"SELECT 1 FROM quotations WHERE id = :id AND {_SCOPE}"), {"id": values["quotation_id"], "agency": agency_id}):
        raise LinkRefused("That quotation wasn't found. Choose the quotation again.")


def _one(connection, agency_id: str | None, card_id: str) -> Card | None:
    row = connection.execute(text(f"{_SELECT} WHERE id = :id AND {_SCOPE}"), {"id": card_id, "agency": agency_id}).mappings().one_or_none()
    return Card(**row) if row else None


def listing(agency_id: str | None) -> list[Card]:
    """The owner's cards: the earliest follow-up first, then the latest change."""
    with agencies.application_engine().begin() as connection:
        rows = connection.execute(text(f"{_SELECT} WHERE {_SCOPE} ORDER BY follow_up_on NULLS LAST, updated_at DESC LIMIT {LIMIT}"),
                                  {"agency": agency_id}).mappings().all()
    return [Card(**row) for row in rows]


def create(agency_id: str | None, user_id: str, values: dict) -> Card:
    card_id = str(uuid4())
    with agencies.application_engine().begin() as connection:
        _check_links(connection, agency_id, values)
        columns = ", ".join(_FIELDS)
        params = ", ".join(f":{name}" for name in _FIELDS)
        connection.execute(
            text(f"INSERT INTO customer_board_cards (id, agency_id, created_by_user_id, {columns}) VALUES (:id, :agency, :user, {params})"),
            {"id": card_id, "agency": agency_id, "user": user_id, **{name: values.get(name) for name in _FIELDS}})
        return _one(connection, agency_id, card_id)  # type: ignore[return-value]


def update(agency_id: str | None, card_id: str, changes: dict) -> Card | None:
    changes = {name: value for name, value in changes.items() if name in _FIELDS}
    with agencies.application_engine().begin() as connection:
        if _one(connection, agency_id, card_id) is None:
            return None
        _check_links(connection, agency_id, changes)
        if changes:
            assignments = ", ".join(f"{name} = :{name}" for name in changes)
            connection.execute(text(f"UPDATE customer_board_cards SET {assignments}, updated_at = now() WHERE id = :id"),
                               {**changes, "id": card_id})
        return _one(connection, agency_id, card_id)


def delete(agency_id: str | None, card_id: str) -> bool:
    with agencies.application_engine().begin() as connection:
        return bool(connection.execute(text(f"DELETE FROM customer_board_cards WHERE id = :id AND {_SCOPE}"),
                                       {"id": card_id, "agency": agency_id}).rowcount)


def claim_due_follow_ups(today: date) -> list[dict]:
    """Open cards whose follow-up date has arrived and wasn't reminded for that date, marked as reminded in the same
    statement so a date is sent once. With each: the email of the person who added it (only while their account is active,
    and, for an agency's card, while they still belong to that active agency)."""
    with agencies.application_engine().begin() as connection:
        rows = connection.execute(text(
            "UPDATE customer_board_cards c SET reminded_for = c.follow_up_on FROM users u"
            " WHERE c.follow_up_on <= :today AND c.reminded_for IS DISTINCT FROM c.follow_up_on AND" + _REMINDABLE +
            " RETURNING c.id, c.customer_name, c.stage, c.follow_up_on, u.email AS to_email"), {"today": today}).mappings().all()
    return [dict(row) for row in rows]


def claim_due_time_limits(now: datetime) -> list[dict]:
    """Open cards whose ticketing time limit is still ahead but within its reminder time, marked as reminded for that limit
    in the same statement. A changed limit is reminded again. With each: the email of the person who added it."""
    with agencies.application_engine().begin() as connection:
        rows = connection.execute(text(
            "UPDATE customer_board_cards c SET ticket_reminded_for = c.ticket_by FROM users u"
            " WHERE c.ticket_by > :now AND c.ticket_by - make_interval(hours => COALESCE(c.ticket_remind_hours, :hours)) <= :now"
            " AND c.ticket_reminded_for IS DISTINCT FROM c.ticket_by AND" + _REMINDABLE +
            " RETURNING c.id, c.customer_name, c.pnr, c.ticket_by, u.email AS to_email"),
            {"now": now, "hours": REMIND_HOURS}).mappings().all()
    return [dict(row) for row in rows]


def release_time_limit(card_id: str) -> None:
    """The reminder didn't go out: send it on a later pass."""
    with agencies.application_engine().begin() as connection:
        connection.execute(text("UPDATE customer_board_cards SET ticket_reminded_for = NULL WHERE id = :id"), {"id": card_id})
