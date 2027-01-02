"""Soft delete (migration 0095): an archived booking, quotation or customer keeps its row and everything linked to it,
and is left out of every list until a Super Admin restores it."""

from __future__ import annotations

import json
from uuid import uuid4

from sqlalchemy import text

from app.db import agencies


def not_archived(alias: str) -> str:
    """SQL condition. Reading the row as JSON keeps it true before migration 0095 has run."""
    return f"(to_jsonb({alias}) ->> 'archived_at') IS NULL"


class ArchiveError(Exception):
    def __init__(self, status: int, code: str, message: str):
        super().__init__(message)
        self.status, self.code, self.message = status, code, message


#: kind -> (table, the column its id is given as)
_TABLES = {"booking": ("bookings", "reference"), "quotation": ("quotations", "id"), "customer": ("saved_people", "id")}

_LISTS = {
    "booking": "SELECT x.reference AS id, x.reference AS label, x.agency_id, x.archived_at, x.archived_by_user_id FROM bookings x",
    "quotation": "SELECT x.id, CONCAT_WS(' · ', 'Quote ' || x.number, x.customer_name) AS label, x.agency_id, x.archived_at,"
                 " x.archived_by_user_id FROM quotations x",
    "customer": "SELECT x.id, TRIM(CONCAT(x.first_name, ' ', x.last_name)) AS label, x.owner_agency_id AS agency_id, x.archived_at,"
                " x.archived_by_user_id FROM saved_people x",
}


def _require_columns(connection) -> None:
    if not connection.scalar(text("SELECT 1 FROM information_schema.columns WHERE table_schema = current_schema()"
                                  " AND table_name = 'saved_people' AND column_name = 'archived_at'")):
        raise ArchiveError(503, "archive_not_ready", "Archiving isn't available until the database is updated.")


def _booking_has_money_or_tickets(connection, row) -> bool:
    """Only a booking that never took money or got a ticket may be archived, so no total, ledger or wallet changes."""
    if row["booking_status"] not in ("expired", "cancelled"):
        return True
    if (row["payment_status"] or "unpaid") != "unpaid" or (row["issuance_status"] or "not_issued") != "not_issued":
        return True
    return bool(connection.scalar(text(
        "SELECT EXISTS (SELECT 1 FROM booking_payments WHERE booking_id = :b)"
        " OR EXISTS (SELECT 1 FROM booking_travelers WHERE booking_id = :b AND ticket_number IS NOT NULL)"), {"b": row["id"]}))


def _history(connection, kind: str, row_id: str, actor: str, action: str) -> None:
    """The booking's and the customer's own history. A quotation has none: its row keeps who archived it."""
    if kind == "booking":
        connection.execute(
            text("INSERT INTO booking_events (id, booking_id, actor_user_id, action, details, created_at)"
                 " VALUES (:id, :row, :a, :action, CAST(:d AS jsonb), clock_timestamp())"),
            {"id": str(uuid4()), "row": row_id, "a": actor, "action": f"booking_{action}", "d": json.dumps({})})
    elif kind == "customer":
        connection.execute(
            text("INSERT INTO saved_person_events (id, person_id, actor_user_id, action, details)"
                 " VALUES (:id, :row, :a, :action, CAST(:d AS jsonb))"),
            {"id": str(uuid4()), "row": row_id, "a": actor, "action": action, "d": json.dumps({})})


def set_archived(kind: str, record_id: str, actor: str, archived: bool) -> None:
    table, key = _TABLES[kind]
    with agencies.application_engine().begin() as connection:
        _require_columns(connection)
        row = connection.execute(text(f"SELECT * FROM {table} WHERE {key} = :id FOR UPDATE"), {"id": record_id}).mappings().one_or_none()
        if row is None:
            raise ArchiveError(404, "not_found", f"No such {kind}.")
        if bool(row["archived_at"]) == archived:
            raise ArchiveError(409, "no_change", f"That {kind} is {'already' if archived else 'not'} archived.")
        if kind == "booking" and archived and _booking_has_money_or_tickets(connection, row):
            raise ArchiveError(409, "booking_in_use",
                               "Only an expired or cancelled booking with no payment and no ticket can be archived.")
        connection.execute(
            text(f"UPDATE {table} SET archived_at = CASE WHEN :on THEN now() END, archived_by_user_id = CASE WHEN :on THEN :a END"
                 f" WHERE {key} = :id"), {"on": archived, "a": actor, "id": record_id})
        _history(connection, kind, row["id"], actor, "archived" if archived else "restored")


def listing(kind: str) -> list[dict]:
    """Archived records of one kind, latest first."""
    with agencies.application_engine().begin() as connection:
        _require_columns(connection)
        rows = connection.execute(text(
            f"SELECT r.id, r.label, a.name AS agency_name, r.archived_at, u.display_name AS archived_by"
            f" FROM ({_LISTS[kind]} WHERE x.archived_at IS NOT NULL) r"
            " LEFT JOIN agencies a ON a.id = r.agency_id LEFT JOIN users u ON u.id = r.archived_by_user_id"
            " ORDER BY r.archived_at DESC, r.id")).mappings().all()
    return [dict(row) for row in rows]
