"""Booking owner and assignment (gateway#88, migration 0086). Back office only: agency and customer code never reads this.

Read apart from the bookings themselves, so the Bookings screens keep working until the migration has run."""

from __future__ import annotations

import logging
from dataclasses import dataclass

from fastapi import HTTPException
from sqlalchemy import bindparam, text
from sqlalchemy.exc import SQLAlchemyError

from app.core.field_visibility import BACK_OFFICE_ROLES
from app.db import agencies
from app.db.supplier_bookings import _event

logger = logging.getLogger(__name__)


class AssignRefused(Exception):
    def __init__(self, status: int, message: str):
        super().__init__(message)
        self.status = status
        self.message = message


@dataclass(frozen=True)
class Owner:
    user_id: str
    name: str | None


@dataclass(frozen=True)
class Assignee:
    user_id: str
    name: str | None
    role: str


_NAME = "coalesce(nullif(u.display_name, ''), u.email)"
_ASSIGNEES = (f"SELECT u.id, {_NAME} AS name, r.name AS role FROM users u JOIN roles r ON r.id = u.role_id"
              " WHERE u.active AND r.name IN :roles")


def _assignees_query(extra: str):
    return text(_ASSIGNEES + extra).bindparams(bindparam("roles", expanding=True))


def read() -> dict[str, Owner] | None:
    """Booking reference -> owner, for the bookings that have one. None: owners can't be read (logged)."""
    try:
        with agencies.application_engine().begin() as connection:
            rows = connection.execute(text(
                f"SELECT b.reference, u.id, {_NAME} AS name FROM bookings b JOIN users u ON u.id = b.owner_user_id")).mappings().all()
    except (HTTPException, SQLAlchemyError):
        logger.warning("Booking owners not read")
        return None
    return {row["reference"]: Owner(row["id"], row["name"]) for row in rows}


def assignees() -> list[Assignee]:
    """Who a booking can be assigned to: active back-office users, by name."""
    with agencies.application_engine().begin() as connection:
        rows = connection.execute(_assignees_query(f" ORDER BY lower({_NAME}), u.id"), {"roles": sorted(BACK_OFFICE_ROLES)}).mappings().all()
    return [Assignee(row["id"], row["name"], row["role"]) for row in rows]


def assign(reference: str, user_id: str, actor_user_id: str) -> Owner:
    """Set the booking's owner and log it. Assigning the current owner again changes and logs nothing."""
    with agencies.application_engine().begin() as connection:
        booking = connection.execute(text("SELECT id, owner_user_id FROM bookings WHERE reference = :r FOR UPDATE"),
                                     {"r": reference}).mappings().one_or_none()
        if booking is None:
            raise AssignRefused(404, "Booking not found.")
        user = connection.execute(_assignees_query(" AND u.id = :id"),
                                  {"roles": sorted(BACK_OFFICE_ROLES), "id": user_id}).mappings().one_or_none()
        if user is None:
            raise AssignRefused(422, "Choose an active staff member.")
        if booking["owner_user_id"] != user_id:
            connection.execute(text("UPDATE bookings SET owner_user_id = :u WHERE id = :b"), {"u": user_id, "b": booking["id"]})
            details = {"owner_user_id": user_id}
            if booking["owner_user_id"]:
                details["previous_owner_user_id"] = booking["owner_user_id"]
            _event(connection, booking["id"], actor_user_id, "booking_assigned", details)
    return Owner(user["id"], user["name"])


def unassign(reference: str, actor_user_id: str) -> None:
    """Remove the booking's owner and log it. A booking without an owner changes and logs nothing."""
    with agencies.application_engine().begin() as connection:
        booking = connection.execute(text("SELECT id, owner_user_id FROM bookings WHERE reference = :r FOR UPDATE"),
                                     {"r": reference}).mappings().one_or_none()
        if booking is None:
            raise AssignRefused(404, "Booking not found.")
        if booking["owner_user_id"]:
            connection.execute(text("UPDATE bookings SET owner_user_id = NULL WHERE id = :b"), {"b": booking["id"]})
            _event(connection, booking["id"], actor_user_id, "booking_unassigned", {"previous_owner_user_id": booking["owner_user_id"]})
