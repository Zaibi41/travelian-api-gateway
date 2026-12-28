"""The last invoice number given to each issuer of a PNR invoice (migration 0080). The invoice itself is not stored."""

from __future__ import annotations

from sqlalchemy import text

from app.db import agencies


def take(agency_id: str | None) -> int:
    """The issuer's next number: an agency's own series, or Travelian's."""
    with agencies.application_engine().begin() as connection:
        return connection.execute(
            text("INSERT INTO pnr_invoice_numbers (owner, last_number) VALUES (:owner, 1)"
                 " ON CONFLICT (owner) DO UPDATE SET last_number = pnr_invoice_numbers.last_number + 1 RETURNING last_number"),
            {"owner": agency_id or "travelian"}).scalar_one()
