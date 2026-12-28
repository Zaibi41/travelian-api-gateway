"""Ticket quotations (migration 0060). One row per quotation; the money is whole minor units, the flights a snapshot."""

from __future__ import annotations

import json
import secrets
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
from uuid import uuid4

from sqlalchemy import text

from app.db import agencies

EXPIRING_WINDOW = timedelta(hours=2)

_SELECT = """SELECT q.id, q.share_token, q.agency_id, a.name AS agency_name, a.contact_phone, a.contact_email, a.website, q.created_by_user_id, q.customer_name, q.search_request,
       q.itinerary, q.currency, q.fare_minor, q.markup_minor, q.valid_until, q.status, q.sent_at, q.accepted_at, q.revision, q.created_at,
       q.booking_id, bk.reference AS booking_reference, q.package,
       EXISTS (SELECT 1 FROM agency_logos al WHERE al.agency_id = q.agency_id) AS has_logo
       FROM quotations q LEFT JOIN agencies a ON a.id = q.agency_id LEFT JOIN bookings bk ON bk.id = q.booking_id"""


def nights(hotel: dict) -> int:
    return (date.fromisoformat(hotel["check_out"]) - date.fromisoformat(hotel["check_in"])).days


def line_amount(kind: str, line: dict) -> int:
    if kind == "hotels":
        return nights(line) * line["rooms"] * line["rate_minor"]
    if kind == "visas":
        return line["passengers"] * line["fee_minor"]
    return line["quantity"] * line["rate_minor"]


def package_totals(flights_minor: int, package: dict | None) -> dict:
    """Every sum of a quotation, in minor units: the only place they are added up."""
    package = package or {}
    subtotal = flights_minor + sum(line_amount(kind, line) for kind in ("hotels", "visas", "services") for line in package.get(kind, []))
    discount, received = package.get("discount_minor", 0), package.get("received_minor", 0)
    total = subtotal - discount
    return {"subtotal": subtotal, "discount": discount, "total": total, "received": received, "balance": total - received}


@dataclass(frozen=True)
class Quotation:
    id: str
    share_token: str
    agency_id: str | None
    agency_name: str | None
    created_by_user_id: str
    customer_name: str | None
    search_request: dict
    itinerary: list[dict]
    currency: str
    fare_minor: int
    markup_minor: int
    valid_until: datetime
    stored_status: str
    sent_at: datetime | None
    accepted_at: datetime | None
    revision: int
    created_at: datetime
    booking_id: str | None = None
    booking_reference: str | None = None
    has_logo: bool = False
    contact_phone: str | None = None  # the agency's own details for its documents' footer (issue 373)
    contact_email: str | None = None
    website: str | None = None
    package: dict | None = None  # hotel, visa and service lines, discount, received (migration 0079)

    @property
    def flights_minor(self) -> int:
        return self.fare_minor + self.markup_minor

    @property
    def total_minor(self) -> int:
        return package_totals(self.flights_minor, self.package)["total"]

    def status(self, now: datetime | None = None) -> str:
        """draft, sent, accepted, or expired (valid_until passed and not accepted)."""
        if self.stored_status == "accepted":
            return "accepted"
        return "expired" if self.valid_until <= (now or datetime.now(timezone.utc)) else self.stored_status

    def expiring(self, now: datetime | None = None) -> bool:
        now = now or datetime.now(timezone.utc)
        return self.stored_status != "accepted" and now < self.valid_until <= now + EXPIRING_WINDOW


def _quotation(row) -> Quotation:
    return Quotation(row["id"], row["share_token"], row["agency_id"], row["agency_name"], row["created_by_user_id"], row["customer_name"],
                     row["search_request"], row["itinerary"], row["currency"], int(row["fare_minor"]), int(row["markup_minor"]),
                     row["valid_until"], row["status"], row["sent_at"], row["accepted_at"], int(row["revision"]), row["created_at"],
                     row["booking_id"], row["booking_reference"], bool(row["has_logo"]),
                     row["contact_phone"], row["contact_email"], row["website"], row["package"])


def insert(*, agency_id: str | None, user_id: str, customer_name: str | None, search_request: dict, itinerary: list[dict], currency: str,
           fare_minor: int, markup_minor: int, valid_until: datetime) -> Quotation:
    quotation_id = str(uuid4())
    with agencies.application_engine().begin() as connection:
        connection.execute(
            text("INSERT INTO quotations (id, share_token, agency_id, created_by_user_id, customer_name, search_request, itinerary, currency,"
                 " fare_minor, markup_minor, valid_until) VALUES (:id, :token, :agency, :user, :customer, CAST(:request AS jsonb),"
                 " CAST(:itinerary AS jsonb), :currency, :fare, :markup, :valid)"),
            {"id": quotation_id, "token": secrets.token_urlsafe(24), "agency": agency_id, "user": user_id, "customer": customer_name,
             "request": json.dumps(search_request), "itinerary": json.dumps(itinerary), "currency": currency, "fare": fare_minor,
             "markup": markup_minor, "valid": valid_until})
        row = connection.execute(text(_SELECT + " WHERE q.id = :id"), {"id": quotation_id}).mappings().one()
    return _quotation(row)


def sender(agency_id: str) -> dict:
    """The agency's own name, contact details and whether it has a logo, as a quotation of theirs would print them."""
    with agencies.application_engine().begin() as connection:
        row = connection.execute(
            text("SELECT a.name AS agency_name, a.contact_phone, a.contact_email, a.website,"
                 " EXISTS (SELECT 1 FROM agency_logos al WHERE al.agency_id = a.id) AS has_logo FROM agencies a WHERE a.id = :id"),
            {"id": agency_id}).mappings().one_or_none()
    return dict(row) if row else {}


def latest_markup(agency_id: str | None) -> tuple[int, int, float | None] | None:
    """(fare_minor, markup_minor, markup_percent) of the newest flight quotation of this scope (None: Travelian's own)."""
    with agencies.application_engine().begin() as connection:
        row = connection.execute(
            text("SELECT fare_minor, markup_minor, search_request->>'markup_percent' AS percent FROM quotations"
                 " WHERE agency_id IS NOT DISTINCT FROM :agency AND search_request->>'product' IS DISTINCT FROM 'group'"
                 " ORDER BY created_at DESC LIMIT 1"), {"agency": agency_id}).mappings().one_or_none()
    if row is None:
        return None
    return int(row["fare_minor"]), int(row["markup_minor"]), float(row["percent"]) if row["percent"] is not None else None


def get(quotation_id: str) -> Quotation | None:
    with agencies.application_engine().begin() as connection:
        row = connection.execute(text(_SELECT + " WHERE q.id = :id"), {"id": quotation_id}).mappings().one_or_none()
    return _quotation(row) if row else None


def get_by_token(token: str) -> Quotation | None:
    with agencies.application_engine().begin() as connection:
        row = connection.execute(text(_SELECT + " WHERE q.share_token = :token"), {"token": token}).mappings().one_or_none()
    return _quotation(row) if row else None


def listing(*, agency_id: str | None, scoped: bool, status: str | None, q: str | None, limit: int, offset: int,
            now: datetime | None = None) -> tuple[int, list[Quotation]]:
    """Newest first. `scoped`: only this agency's quotations (an agency user); otherwise every quotation (back office)."""
    now = now or datetime.now(timezone.utc)
    where, params = [], {"now": now, "soon": now + EXPIRING_WINDOW, "limit": limit, "offset": offset}
    if scoped:
        where.append("q.agency_id = :agency")
        params["agency"] = agency_id
    if status == "draft" or status == "sent":
        where.append("q.status = :status AND q.valid_until > :now")
        params["status"] = status
    elif status == "accepted":
        where.append("q.status = 'accepted'")
    elif status == "expired":
        where.append("q.status <> 'accepted' AND q.valid_until <= :now")
    elif status == "expiring":
        where.append("q.status <> 'accepted' AND q.valid_until > :now AND q.valid_until <= :soon")
    if q:
        where.append("(q.customer_name ILIKE :q OR a.name ILIKE :q)")
        params["q"] = "%" + q.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_") + "%"
    clause = (" WHERE " + " AND ".join(where)) if where else ""
    with agencies.application_engine().begin() as connection:
        total = connection.scalar(text("SELECT count(*) FROM quotations q LEFT JOIN agencies a ON a.id = q.agency_id" + clause), params)
        rows = connection.execute(text(_SELECT + clause + " ORDER BY q.created_at DESC, q.id LIMIT :limit OFFSET :offset"), params).mappings().all()
    return int(total or 0), [_quotation(row) for row in rows]


def mark_sent(quotation_id: str) -> Quotation | None:
    with agencies.application_engine().begin() as connection:
        connection.execute(text("UPDATE quotations SET status = 'sent', sent_at = now(), updated_at = now()"
                                " WHERE id = :id AND status <> 'accepted'"), {"id": quotation_id})
    return get(quotation_id)


def revise(quotation_id: str, *, fields: dict, fare_minor: int | None = None) -> Quotation | None:
    """A revised quotation goes back to a draft (it has to be sent again). `fields`: any of customer_name, markup_minor, valid_until,
    package."""
    sets, params = ["status = 'draft'", "sent_at = NULL", "revision = revision + 1", "updated_at = now()"], {"id": quotation_id}
    for name in ("customer_name", "markup_minor", "valid_until"):
        if name in fields:
            sets.append(f"{name} = :{name}")
            params[name] = fields[name]
    if "package" in fields:
        sets.append("package = CAST(:package AS jsonb)")
        params["package"] = json.dumps(fields["package"]) if fields["package"] else None
    if fare_minor is not None:
        sets.append("fare_minor = :fare")
        params["fare"] = fare_minor
    with agencies.application_engine().begin() as connection:
        connection.execute(text(f"UPDATE quotations SET {', '.join(sets)} WHERE id = :id AND status <> 'accepted'"), params)
    return get(quotation_id)


def find_booking(reference: str) -> dict | None:
    """The booking a quotation is to be linked to, by the reference the site shows (TRV-...)."""
    with agencies.application_engine().begin() as connection:
        row = connection.execute(
            text("SELECT id, reference, product, agency_id, created_by_user_id, created_at, currency, itinerary FROM bookings WHERE reference = :ref"),
            {"ref": reference}).mappings().one_or_none()
    return dict(row) if row else None


def link_booking(quotation_id: str, booking_id: str) -> Quotation | None:
    """The quotation became this booking: it is Accepted from now on. Only a quotation with no booking yet is linked (the
    database also refuses a booking that already belongs to another quotation)."""
    with agencies.application_engine().begin() as connection:
        connection.execute(text("UPDATE quotations SET status = 'accepted', accepted_at = now(), booking_id = :booking, updated_at = now()"
                                " WHERE id = :id AND booking_id IS NULL"), {"id": quotation_id, "booking": booking_id})
    return get(quotation_id)


def pending_count(*, agency_id: str | None, scoped: bool, now: datetime | None = None) -> int:
    """Quotes drafted but not sent or accepted (and still valid). `scoped`: only this agency's (an agency user); otherwise all."""
    where, params = ["q.status = 'draft'", "q.valid_until > :now"], {"now": now or datetime.now(timezone.utc)}
    if scoped:
        where.append("q.agency_id = :agency")
        params["agency"] = agency_id
    with agencies.application_engine().begin() as connection:
        return int(connection.scalar(text("SELECT count(*) FROM quotations q WHERE " + " AND ".join(where)), params) or 0)


def logo_of_agency(agency_id: str | None):
    """(media_type, bytes) of this agency's logo, or None."""
    from app.db import agency_logos

    return agency_logos.get(agency_id) if agency_id else None


def logo_of(quotation_id: str):
    """(media_type, bytes) of the logo of the agency that made this quotation, or None (Travelian's own, or no logo set)."""
    from app.db import agency_logos

    quotation = get(quotation_id)
    return logo_of_agency(quotation.agency_id) if quotation else None
