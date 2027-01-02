"""booking_customer_links: the token hash of each customer page link (app/services/customer_trip.py). Never the token itself."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from uuid import uuid4

from sqlalchemy import text

from app.db import agencies
from app.db.archive import not_archived


@dataclass(frozen=True)
class Link:
    created_at: datetime
    expires_at: datetime


def booking_ids(reference: str) -> tuple[str, str | None] | None:
    """(bookings.id, the agency the booking belongs to): stamped on it, else the agency of the user who made it."""
    with agencies.application_engine().begin() as connection:
        row = connection.execute(text(
            "SELECT b.id, COALESCE(b.agency_id, (SELECT x.agency_id FROM agency_cognito_assignments x"
            " WHERE x.user_id = b.created_by_user_id LIMIT 1)) AS agency_id FROM bookings b WHERE b.reference = :r"),
            {"r": reference}).one_or_none()
    return (row.id, row.agency_id) if row else None


def current(booking_id: str, now: datetime) -> Link | None:
    """The link that opens this booking now, if any."""
    with agencies.application_engine().begin() as connection:
        row = connection.execute(text(
            "SELECT created_at, expires_at FROM booking_customer_links WHERE booking_id = :b AND revoked_at IS NULL"
            " AND expires_at > :now"), {"b": booking_id, "now": now}).one_or_none()
    return Link(row.created_at, row.expires_at) if row else None


def replace(booking_id: str, token_hash: str, user_id: str, now: datetime, expires_at: datetime) -> None:
    """Turn off the booking's link and store the new one, in one transaction."""
    with agencies.application_engine().begin() as connection:
        # The booking row is locked so two people creating at once can't both leave a link on.
        connection.execute(text("SELECT 1 FROM bookings WHERE id = :b FOR UPDATE"), {"b": booking_id})
        _revoke(connection, booking_id, now)
        connection.execute(text(
            "INSERT INTO booking_customer_links (id, booking_id, token_hash, created_by_user_id, created_at, expires_at)"
            " VALUES (:id, :b, :h, :u, :now, :e)"),
            {"id": str(uuid4()), "b": booking_id, "h": token_hash, "u": user_id, "now": now, "e": expires_at})


def revoke(booking_id: str, now: datetime) -> None:
    with agencies.application_engine().begin() as connection:
        _revoke(connection, booking_id, now)


def _revoke(connection, booking_id: str, now: datetime) -> None:
    connection.execute(text("UPDATE booking_customer_links SET revoked_at = :now WHERE booking_id = :b AND revoked_at IS NULL"),
                       {"b": booking_id, "now": now})


def booking_for(token_hash: str, now: datetime) -> str | None:
    """The booking reference a link opens, or None (unknown, turned off or expired: the caller can't tell which)."""
    with agencies.application_engine().begin() as connection:
        return connection.scalar(text(
            "SELECT b.reference FROM booking_customer_links l JOIN bookings b ON b.id = l.booking_id"
            " WHERE l.token_hash = :h AND l.revoked_at IS NULL AND l.expires_at > :now AND " + not_archived("b")), {"h": token_hash, "now": now})
