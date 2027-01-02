"""Ticket quotations (migrations 0060, 0079). One row per quotation; the money is whole minor units, the flights a snapshot."""

from __future__ import annotations

import json
import secrets
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
from uuid import uuid4

from sqlalchemy import text

from app.db import agencies
from app.db.archive import not_archived

EXPIRING_WINDOW = timedelta(hours=2)
#: An archived quotation (migration 0095) is not listed, opened, shared or copied from.
_LIVE = not_archived("q")

_SELECT = """SELECT q.id, q.share_token, q.agency_id, a.name AS agency_name, a.contact_phone, a.contact_email, a.website, a.tagline, a.office_address, q.created_by_user_id, q.number, q.tax_minor, u.display_name AS prepared_by, q.customer_name, q.search_request,
       q.itinerary, q.currency, q.fare_minor, q.markup_minor, q.valid_until, q.status, q.sent_at, q.accepted_at, q.revision, q.created_at,
       q.booking_id, bk.reference AS booking_reference, q.source, q.product, q.price_lines, q.package, q.refund_note, q.notes,
       q.extra_lines, q.discount_minor, q.received_minor, q.show_balance, q.customer_phone, q.customer_email, q.show_contact,
       CASE WHEN q.agency_id IS NULL THEN (SELECT quote_terms FROM quote_settings WHERE id = 1) ELSE a.quote_terms END AS quote_terms,
       EXISTS (SELECT 1 FROM agency_logos al WHERE al.agency_id = q.agency_id) AS has_logo
       FROM quotations q LEFT JOIN agencies a ON a.id = q.agency_id LEFT JOIN bookings bk ON bk.id = q.booking_id LEFT JOIN users u ON u.id = q.created_by_user_id"""


def hotel_nights(line: dict) -> int:
    return (date.fromisoformat(str(line["check_out"])) - date.fromisoformat(str(line["check_in"]))).days


def extra_amount(line: dict) -> int:
    """The price of one visa, hotel or service line: the only place it is multiplied."""
    if line["kind"] == "hotel":
        return line["rooms"] * hotel_nights(line) * line["rate_minor"]
    if line["kind"] == "visa":
        return line["passengers"] * line["fee_minor"]
    return line["quantity"] * line["rate_minor"]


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
    source: str = "search"  # search, group or manual (migration 0079)
    product: str | None = None  # manual only: flight or umrah
    price_lines: list[dict] | None = None  # manual only: kind, label, count, cost_minor, price_minor
    package: dict | None = None  # Umrah only
    refund_note: str | None = None
    notes: str | None = None
    extra_lines: list[dict] | None = None  # visa, transport and other priced lines
    discount_minor: int = 0
    received_minor: int = 0  # shown only; never posted anywhere
    show_balance: bool = False
    customer_phone: str | None = None
    customer_email: str | None = None
    show_contact: bool = False
    quote_terms: str | None = None  # the sender's current terms, printed on manual quotations
    number: int | None = None  # printed as Q-10001; None before it is saved
    tax_minor: int = 0
    prepared_by: str | None = None  # the name of the person who made it
    tagline: str | None = None  # the agency's letterhead (with its contacts above)
    office_address: str | None = None

    @property
    def subtotal_minor(self) -> int:
        return self.fare_minor + self.markup_minor + sum(extra_amount(line) for line in self.extra_lines or [])

    @property
    def total_minor(self) -> int:
        return self.subtotal_minor - self.discount_minor + self.tax_minor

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
                     row["contact_phone"], row["contact_email"], row["website"], row["source"], row["product"], row["price_lines"],
                     row["package"], row["refund_note"], row["notes"], row["extra_lines"], int(row["discount_minor"]),
                     int(row["received_minor"]), row["show_balance"], row["customer_phone"], row["customer_email"], row["show_contact"],
                     row["quote_terms"], row["number"], int(row["tax_minor"]), row["prepared_by"],
                     row["tagline"], row["office_address"])


def _json(value) -> str | None:
    return None if value is None else json.dumps(value)


def insert(*, agency_id: str | None, user_id: str, customer_name: str | None, search_request: dict, itinerary: list[dict], currency: str,
           fare_minor: int, markup_minor: int, valid_until: datetime, source: str = "search", product: str | None = None,
           price_lines: list[dict] | None = None, package: dict | None = None, refund_note: str | None = None,
           notes: str | None = None, extra_lines: list[dict] | None = None, discount_minor: int = 0, customer_phone: str | None = None,
           customer_email: str | None = None, show_contact: bool = False, tax_minor: int = 0) -> Quotation:
    quotation_id = str(uuid4())
    with agencies.application_engine().begin() as connection:
        connection.execute(
            text("INSERT INTO quotations (id, share_token, agency_id, created_by_user_id, customer_name, search_request, itinerary, currency,"
                 " fare_minor, markup_minor, valid_until, source, product, price_lines, package, refund_note, notes, extra_lines, discount_minor, customer_phone,"
                 " customer_email, show_contact, tax_minor)"
                 " VALUES (:id, :token, :agency, :user, :customer, CAST(:request AS jsonb), CAST(:itinerary AS jsonb), :currency, :fare,"
                 " :markup, :valid, :source, :product, CAST(:lines AS jsonb), CAST(:package AS jsonb), :refund, :notes, CAST(:extra AS jsonb), :discount,"
                 " :phone, :email, :contact, :tax)"),
            {"id": quotation_id, "token": secrets.token_urlsafe(24), "agency": agency_id, "user": user_id, "customer": customer_name,
             "request": json.dumps(search_request), "itinerary": json.dumps(itinerary), "currency": currency, "fare": fare_minor,
             "markup": markup_minor, "valid": valid_until, "source": source, "product": product, "lines": _json(price_lines),
             "package": _json(package), "refund": refund_note, "notes": notes, "extra": _json(extra_lines), "discount": discount_minor,
             "phone": customer_phone, "email": customer_email, "contact": show_contact, "tax": tax_minor})
        row = connection.execute(text(_SELECT + " WHERE q.id = :id"), {"id": quotation_id}).mappings().one()
    return _quotation(row)


def of_booking(reference: str, agency_id: str) -> Quotation | None:
    """The agency's latest quotation that was turned into this booking."""
    with agencies.application_engine().begin() as connection:
        row = connection.execute(text(_SELECT + f" WHERE {_LIVE} AND bk.reference = :reference AND q.agency_id = :agency ORDER BY q.created_at DESC LIMIT 1"),
                                 {"reference": reference, "agency": agency_id}).mappings().first()
    return _quotation(row) if row else None


def sender(agency_id: str) -> dict:
    """The agency's own name, contact details and whether it has a logo, as a quotation of theirs would print them."""
    with agencies.application_engine().begin() as connection:
        row = connection.execute(
            text("SELECT a.name AS agency_name, a.contact_phone, a.contact_email, a.website, a.tagline, a.office_address,"
                 " a.quote_terms, EXISTS (SELECT 1 FROM agency_logos al WHERE al.agency_id = a.id) AS has_logo FROM agencies a WHERE a.id = :id"),
            {"id": agency_id}).mappings().one_or_none()
    return dict(row) if row else {}


def quote_terms(agency_id: str | None) -> str | None:
    """The terms of this agency's quotations (None: Travelian's own)."""
    with agencies.application_engine().begin() as connection:
        if agency_id is None:
            return connection.scalar(text("SELECT quote_terms FROM quote_settings WHERE id = 1"))
        return connection.scalar(text("SELECT quote_terms FROM agencies WHERE id = :id"), {"id": agency_id})


def save_quote_terms(agency_id: str | None, terms: str | None, user_id: str) -> None:
    with agencies.application_engine().begin() as connection:
        if agency_id is None:
            connection.execute(text("INSERT INTO quote_settings (id, quote_terms, updated_by_user_id) VALUES (1, :terms, :user)"
                                    " ON CONFLICT (id) DO UPDATE SET quote_terms = :terms, updated_by_user_id = :user, updated_at = now()"),
                               {"terms": terms, "user": user_id})
        else:
            connection.execute(text("UPDATE agencies SET quote_terms = :terms, updated_at = now() WHERE id = :id"),
                               {"terms": terms, "id": agency_id})


def set_received(quotation_id: str, received_minor: int, show_balance: bool) -> Quotation | None:
    """Only a note on the quotation: its status, revision and every ledger and wallet are left alone."""
    with agencies.application_engine().begin() as connection:
        connection.execute(text("UPDATE quotations SET received_minor = :received, show_balance = :show, updated_at = now()"
                                " WHERE id = :id AND source = 'manual'"),
                           {"id": quotation_id, "received": received_minor, "show": show_balance})
    return get(quotation_id)


def latest_manual_request(agency_id: str | None, product: str) -> dict | None:
    """The stored request (it keeps the markup typed) of the newest manual quotation of this product and scope."""
    with agencies.application_engine().begin() as connection:
        return connection.scalar(
            text("SELECT search_request FROM quotations q WHERE agency_id IS NOT DISTINCT FROM :agency AND source = 'manual'"
                 f" AND product = :product AND {_LIVE} ORDER BY created_at DESC LIMIT 1"), {"agency": agency_id, "product": product})


def accept(quotation_id: str) -> Quotation | None:
    """A manual quotation the customer said yes to: Accepted, with no booking."""
    with agencies.application_engine().begin() as connection:
        connection.execute(text("UPDATE quotations SET status = 'accepted', accepted_at = now(), updated_at = now()"
                                " WHERE id = :id AND source = 'manual' AND status <> 'accepted'"), {"id": quotation_id})
    return get(quotation_id)


def latest_markup(agency_id: str | None) -> tuple[int, int, float | None] | None:
    """(fare_minor, markup_minor, markup_percent) of the newest flight quotation of this scope (None: Travelian's own)."""
    with agencies.application_engine().begin() as connection:
        row = connection.execute(
            text("SELECT fare_minor, markup_minor, search_request->>'markup_percent' AS percent FROM quotations q"
                 " WHERE agency_id IS NOT DISTINCT FROM :agency AND search_request->>'product' IS DISTINCT FROM 'group'"
                 " AND source <> 'manual'"
                 f" AND {_LIVE} ORDER BY created_at DESC LIMIT 1"), {"agency": agency_id}).mappings().one_or_none()
    if row is None:
        return None
    return int(row["fare_minor"]), int(row["markup_minor"]), float(row["percent"]) if row["percent"] is not None else None


def get(quotation_id: str) -> Quotation | None:
    with agencies.application_engine().begin() as connection:
        row = connection.execute(text(_SELECT + f" WHERE {_LIVE} AND q.id = :id"), {"id": quotation_id}).mappings().one_or_none()
    return _quotation(row) if row else None


def get_by_token(token: str) -> Quotation | None:
    with agencies.application_engine().begin() as connection:
        row = connection.execute(text(_SELECT + f" WHERE {_LIVE} AND q.share_token = :token"), {"token": token}).mappings().one_or_none()
    return _quotation(row) if row else None


def listing(*, agency_id: str | None, scoped: bool, status: str | None, q: str | None, limit: int, offset: int,
            now: datetime | None = None) -> tuple[int, list[Quotation]]:
    """Newest first. `scoped`: only this agency's quotations (an agency user); otherwise every quotation (back office)."""
    now = now or datetime.now(timezone.utc)
    where, params = [_LIVE], {"now": now, "soon": now + EXPIRING_WINDOW, "limit": limit, "offset": offset}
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
    refund_note, notes, and (manual quotations) search_request, itinerary, price_lines, package."""
    sets, params = ["status = 'draft'", "sent_at = NULL", "revision = revision + 1", "updated_at = now()"], {"id": quotation_id}
    for name in ("customer_name", "markup_minor", "valid_until", "refund_note", "notes", "discount_minor", "tax_minor", "customer_phone",
                 "customer_email", "show_contact"):
        if name in fields:
            sets.append(f"{name} = :{name}")
            params[name] = fields[name]
    for name in ("search_request", "itinerary", "price_lines", "package", "extra_lines"):
        if name in fields:
            sets.append(f"{name} = CAST(:{name} AS jsonb)")
            params[name] = _json(fields[name])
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
    where, params = [_LIVE, "q.status = 'draft'", "q.valid_until > :now"], {"now": now or datetime.now(timezone.utc)}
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


def user_name(user_id: str) -> str | None:
    """The person's name, as "Prepared by" prints it."""
    with agencies.application_engine().begin() as connection:
        return connection.scalar(text("SELECT display_name FROM users WHERE id = :id"), {"id": user_id})
