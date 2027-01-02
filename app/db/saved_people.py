"""Saved people: one record per real person (customer, traveler or both) with their documents.

Owner scope: every record belongs to Travelian (owner None) or one agency; every function takes the
caller's owner and never reads or changes another owner's people. Matching (docs/pii-storage.md):
- Document key: owner + id_type + document country + normalised number (CNIC digits only; passport
  upper-case letters and digits). One live document per key and owner.
- A document already saved for a person with a different name or date of birth: conflict (409).
- Same name and date of birth (or, for customers, the same email or phone) as an existing person,
  without a matching document: a possible duplicate. Nothing is merged automatically; the caller
  chooses (add to that person, or keep separate), and the choice is logged.
Identity is plain text in the sandbox phase; reads that leave the gateway are masked by the API
layer. Events carry ids and field names only.
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from datetime import date, datetime
from typing import Any
from uuid import uuid4

from sqlalchemy import text

from app.core import pii
from app.db import agencies
from app.db.archive import not_archived

# Kept identical to the frozen copy in migration 0017.
BACKFILL_SQL = """
WITH latest AS (
    SELECT DISTINCT ON (b.agency_id, lower(trim(c.email)))
           b.agency_id AS owner, lower(trim(c.email)) AS email_normalized, c.first_name, c.last_name, c.phone_code, c.phone, c.email
      FROM booking_customers c JOIN bookings b ON b.id = c.booking_id
     WHERE c.person_id IS NULL AND trim(coalesce(c.email, '')) <> ''
     ORDER BY b.agency_id, lower(trim(c.email)), c.created_at DESC
)
INSERT INTO saved_people (id, owner_agency_id, first_name, last_name, phone_code, phone, phone_normalized, email, email_normalized)
SELECT gen_random_uuid()::text, l.owner, l.first_name, l.last_name, l.phone_code, l.phone,
       nullif(regexp_replace(coalesce(l.phone_code, '') || regexp_replace(coalesce(l.phone, ''), '^0+', ''), '[^0-9]', '', 'g'), ''),
       l.email, l.email_normalized
  FROM latest l
 WHERE NOT EXISTS (SELECT 1 FROM saved_people p WHERE p.email_normalized = l.email_normalized
                     AND p.owner_agency_id IS NOT DISTINCT FROM l.owner AND p.merged_into_id IS NULL);
UPDATE booking_customers c SET person_id = p.id
  FROM bookings b, saved_people p
 WHERE b.id = c.booking_id AND c.person_id IS NULL AND trim(coalesce(c.email, '')) <> ''
   AND p.email_normalized = lower(trim(c.email)) AND p.owner_agency_id IS NOT DISTINCT FROM b.agency_id AND p.merged_into_id IS NULL;
"""

PERSON_FIELDS = ("title", "first_name", "last_name", "date_of_birth", "nationality", "phone_code", "phone", "email",
                 "passport_single_name", "father_husband_name", "other_names", "name_note")


class PeopleError(Exception):
    """status, a stable code, a message without personal data, and facts for the response."""

    def __init__(self, status: int, code: str, message: str, **extra: Any):
        super().__init__(message)
        self.status, self.code, self.message, self.extra = status, code, message, extra


@dataclass(frozen=True)
class Document:
    id: str
    person_id: str
    id_type: str
    document_country: str
    document_number: str
    document_expiry: date | None
    document_issue_date: date | None = None


@dataclass(frozen=True)
class Person:
    id: str
    owner_agency_id: str | None
    title: str | None
    first_name: str
    last_name: str
    date_of_birth: date | None
    nationality: str | None
    phone_code: str | None
    phone: str | None
    email: str | None
    merged_into_id: str | None
    passport_single_name: bool = False  # issue 333: the passport shows one name, saved as it is in first_name or last_name
    father_husband_name: str | None = None
    other_names: str | None = None
    name_note: str | None = None
    documents: list[Document] = field(default_factory=list)
    last_booking_at: datetime | None = None
    match: str | None = None  # search: document, contact or name
    bookings_count: int = 0
    flag_reason: str | None = None  # the open (restricted) flag, if any
    flagged_at: datetime | None = None
    flagged_by_user_id: str | None = None
    latest_note: str | None = None
    notes_count: int | None = None  # None: not available (agency people, or before migration 0089)


@dataclass(frozen=True)
class DocumentInput:
    id_type: str
    document_country: str
    document_number: str
    document_expiry: date | None = None
    document_issue_date: date | None = None

    @property
    def normalized(self) -> str:
        return pii.normalize_document(self.document_number, self.id_type, self.document_country)


# ---------- helpers ----------

def _same_name(a: str | None, b: str | None) -> bool:
    return " ".join((a or "").lower().split()) == " ".join((b or "").lower().split())


def name_problem(first: str | None, last: str | None, single: bool | None) -> str | None:
    """Issue 333: both names, or (passport has only one name) exactly one. The name is saved as it is on the passport."""
    first, last = (first or "").strip(), (last or "").strip()
    if single:
        return None if bool(first) != bool(last) else "With \"Passport has only one name\", enter that name in one of the two fields and leave the other empty."
    return None if first and last else "Enter the first name and the last name."


def same_person(person: Person, first: str, last: str, birth: date | None) -> bool:
    return _same_name(person.first_name, first) and _same_name(person.last_name, last) and (
        person.date_of_birth is None or birth is None or person.date_of_birth == birth)


def _event(connection, person_id: str, actor: str | None, action: str, details: dict[str, Any]) -> None:
    connection.execute(
        text("INSERT INTO saved_person_events (id, person_id, actor_user_id, action, details) VALUES (:id, :p, :a, :action, CAST(:d AS jsonb))"),
        {"id": str(uuid4()), "p": person_id, "a": actor, "action": action, "d": json.dumps(details, default=str)},
    )


def _owner_clause(column: str = "owner_agency_id") -> str:
    return f"{column} IS NOT DISTINCT FROM :owner"


def _documents(connection, person_ids: list[str]) -> dict[str, list[Document]]:
    if not person_ids:
        return {}
    rows = connection.execute(
        text("SELECT id, person_id, id_type, document_country, document_number, document_expiry, document_issue_date FROM saved_person_documents"
             " WHERE person_id = ANY(:ids) AND removed_at IS NULL ORDER BY created_at"),
        {"ids": person_ids},
    ).mappings().all()
    found: dict[str, list[Document]] = {}
    for row in rows:
        found.setdefault(row["person_id"], []).append(Document(**row))
    return found


_LINKED_BOOKINGS = f"""FROM bookings b WHERE {not_archived('b')} AND b.id IN (
            SELECT booking_id FROM booking_customers WHERE person_id = p.id
            UNION SELECT booking_id FROM booking_travelers WHERE person_id = p.id)"""
_LAST_BOOKING = f"(SELECT max(b.created_at) {_LINKED_BOOKINGS})"

_PERSON_SELECT = f"""SELECT p.id, p.owner_agency_id, p.title, p.first_name, p.last_name, p.date_of_birth, p.nationality, p.phone_code,
       p.phone, p.email, p.merged_into_id, p.passport_single_name, p.father_husband_name, p.other_names, p.name_note,
       {_LAST_BOOKING} AS last_booking_at,
       (SELECT count(*) {_LINKED_BOOKINGS}) AS bookings_count
  FROM saved_people p"""


def _people(connection, where: str, params: dict[str, Any], match: str | None = None) -> list[Person]:
    rows = connection.execute(text(f"{_PERSON_SELECT} WHERE {where}"), params).mappings().all()
    ids = [row["id"] for row in rows]
    docs = _documents(connection, ids)
    # Flags and notes are Travelian's internal fields: never read for an agency's people.
    extras = _flags_and_notes(connection, [row["id"] for row in rows if row["owner_agency_id"] is None])
    return [Person(**row, documents=docs.get(row["id"], []), match=match, **extras.get(row["id"], {})) for row in rows]


def flags_available(connection) -> bool:
    """False until migration 0089 has run. The gateway is deployed before the migration, and people (and holds) must keep
    working in between."""
    return connection.scalar(text("SELECT to_regclass('saved_person_flags') IS NOT NULL AND to_regclass('saved_person_notes') IS NOT NULL"))


def _require_flags(connection) -> None:
    if not flags_available(connection):
        raise PeopleError(503, "flags_not_available", "Flags and notes are not available yet.")


def _flags_and_notes(connection, person_ids: list[str]) -> dict[str, dict[str, Any]]:
    if not person_ids or not flags_available(connection):
        return {}
    found: dict[str, dict[str, Any]] = {person_id: {"notes_count": 0} for person_id in person_ids}
    for row in connection.execute(
        text("SELECT person_id, reason AS flag_reason, flagged_at, flagged_by_user_id FROM saved_person_flags"
             " WHERE person_id = ANY(:ids) AND cleared_at IS NULL"), {"ids": person_ids},
    ).mappings():
        found[row["person_id"]].update({k: v for k, v in row.items() if k != "person_id"})
    for row in connection.execute(
        text("SELECT person_id, count(*) AS notes_count, (array_agg(note ORDER BY created_at DESC))[1] AS latest_note"
             " FROM saved_person_notes WHERE person_id = ANY(:ids) GROUP BY person_id"), {"ids": person_ids},
    ).mappings():
        found[row["person_id"]].update({k: v for k, v in row.items() if k != "person_id"})
    return found


# ---------- list filters and counts ----------

@dataclass(frozen=True)
class PeopleFilters:
    """Filters of the Customers and Travelers lists. today and expiry_limit (today plus six months) give document validity."""

    today: date
    expiry_limit: date
    last_booking: tuple[datetime, datetime, bool] | None = None  # (start, end, end_exclusive)
    document_validity: str | None = None  # valid, expiring or expired
    flag: str | None = None  # normal or restricted
    nationality: str | None = None
    document_expiry_from: date | None = None
    document_expiry_to: date | None = None
    customer_id: str | None = None  # travelers on this customer's bookings


_HAS_DOCUMENT = "EXISTS (SELECT 1 FROM saved_person_documents d WHERE d.person_id = p.id AND d.removed_at IS NULL AND {})"
_VALIDITY = {
    "expired": "d.document_expiry < :f_today",
    "expiring": "d.document_expiry >= :f_today AND d.document_expiry < :f_limit",
    "valid": "d.document_expiry >= :f_limit",
}
_FLAGGED = "EXISTS (SELECT 1 FROM saved_person_flags f WHERE f.person_id = p.id AND f.cleared_at IS NULL)"


def _filter_clause(connection, filters: PeopleFilters | None) -> tuple[str, dict[str, Any]]:
    """Extra conditions (each starting with AND) on saved_people p, with their parameters."""
    if filters is None:
        return "", {}
    clauses: list[str] = []
    params: dict[str, Any] = {}
    if filters.last_booking:
        start, end, end_exclusive = filters.last_booking
        clauses.append(f"{_LAST_BOOKING} >= :f_start AND {_LAST_BOOKING} {'<' if end_exclusive else '<='} :f_end")
        params |= {"f_start": start, "f_end": end}
    if filters.document_validity:
        clauses.append(_HAS_DOCUMENT.format(_VALIDITY[filters.document_validity]))
        params |= {"f_today": filters.today, "f_limit": filters.expiry_limit}
    if filters.flag:
        _require_flags(connection)
        clauses.append(_FLAGGED if filters.flag == "restricted" else f"NOT {_FLAGGED}")
    if filters.nationality:
        clauses.append("p.nationality = :f_nationality")
        params["f_nationality"] = filters.nationality
    expiry = []
    if filters.document_expiry_from:
        expiry.append("d.document_expiry >= :f_expiry_from")
        params["f_expiry_from"] = filters.document_expiry_from
    if filters.document_expiry_to:
        expiry.append("d.document_expiry <= :f_expiry_to")
        params["f_expiry_to"] = filters.document_expiry_to
    if expiry:
        clauses.append(_HAS_DOCUMENT.format(" AND ".join(expiry)))
    if filters.customer_id:
        clauses.append("p.id IN (SELECT t.person_id FROM booking_travelers t JOIN booking_customers c ON c.booking_id = t.booking_id"
                       " JOIN saved_people o ON o.id = c.person_id WHERE o.id = :f_customer AND " + _owner_clause("o.owner_agency_id") + ")")
        params["f_customer"] = filters.customer_id
    return "".join(f" AND {clause}" for clause in clauses), params


# Same name, and the same date of birth, or the same email or phone where one date of birth is missing. A shared phone or
# email alone never counts (many customers carry the agency's own, travelian#538). Pairs staff chose to keep separate
# are left out.
_DUPLICATE = f"""EXISTS (SELECT 1 FROM saved_people o WHERE o.owner_agency_id IS NOT DISTINCT FROM :owner AND o.merged_into_id IS NULL AND {not_archived('o')}
    AND o.id <> p.id AND lower(o.first_name) = lower(p.first_name) AND lower(o.last_name) = lower(p.last_name)
    AND (o.date_of_birth = p.date_of_birth OR ((o.date_of_birth IS NULL OR p.date_of_birth IS NULL)
         AND (o.email_normalized = p.email_normalized OR o.phone_normalized = p.phone_normalized)))
    AND NOT EXISTS (SELECT 1 FROM saved_person_events e WHERE e.action = 'duplicate_choice' AND e.details ->> 'choice' = 'keep_separate'
         AND ((e.person_id = p.id AND e.details ->> 'other_person_id' = o.id) OR (e.person_id = o.id AND e.details ->> 'other_person_id' = p.id))))"""


def counts(owner: str | None, today: date, expiry_limit: date, new_in: tuple[datetime, datetime, bool] | None) -> dict[str, int | None]:
    """The summary cards, over this owner's live (not merged) people. flagged is None for an agency and until migration 0089
    has run."""
    params: dict[str, Any] = {"owner": owner, "f_today": today, "f_limit": expiry_limit}
    new = "count(*)"
    if new_in:
        start, end, end_exclusive = new_in
        new = f"count(*) FILTER (WHERE p.created_at >= :f_start AND p.created_at {'<' if end_exclusive else '<='} :f_end)"
        params |= {"f_start": start, "f_end": end}
    with agencies.application_engine().begin() as connection:
        flagged = f"count(*) FILTER (WHERE {_FLAGGED})" if owner is None and flags_available(connection) else "NULL"
        row = connection.execute(text(
            f"SELECT count(*) AS total, {new} AS new,"
            f" count(*) FILTER (WHERE {_HAS_DOCUMENT.format(_VALIDITY['expiring'])}) AS documents_expiring,"
            " count(*) FILTER (WHERE p.date_of_birth IS NULL OR coalesce(p.nationality, '') = ''"
            "   OR (p.passport_single_name AND trim(p.first_name) = '' AND trim(p.last_name) = '')"
            "   OR (NOT p.passport_single_name AND (trim(p.first_name) = '' OR trim(p.last_name) = ''))) AS missing_details,"
            f" {flagged} AS flagged"
            f" FROM saved_people p WHERE {_owner_clause('p.owner_agency_id')} AND p.merged_into_id IS NULL AND {not_archived('p')}"), params).mappings().one()
        duplicates = connection.scalar(text(
            f"SELECT count(*) FROM saved_people p WHERE {_owner_clause('p.owner_agency_id')} AND p.merged_into_id IS NULL AND {not_archived('p')}"
            f" AND {_DUPLICATE}"), {"owner": owner})
    return {**row, "possible_duplicates": duplicates}


# ---------- flags and notes ----------

def _live(connection, owner: str | None, person_id: str) -> Person:
    person = load(connection, owner, person_id, lock=True)
    if person.merged_into_id:
        raise PeopleError(409, "person_merged", "That person was merged into another record.", merged_into_id=person.merged_into_id)
    return person


def _clear_flag(connection, actor: str, person_id: str) -> bool:
    return bool(connection.execute(
        text("UPDATE saved_person_flags SET cleared_at = clock_timestamp(), cleared_by_user_id = :a"
             " WHERE person_id = :p AND cleared_at IS NULL"), {"a": actor, "p": person_id}).rowcount)


def set_flag(owner: str | None, actor: str, person_id: str, reason: str) -> None:
    """Flag a person as restricted. Flagging again replaces the reason; the old one stays in the history. The audit event
    carries ids only, never the reason's text."""
    with agencies.application_engine().begin() as connection:
        _require_flags(connection)
        _live(connection, owner, person_id)
        _clear_flag(connection, actor, person_id)
        flag_id = str(uuid4())
        connection.execute(text("INSERT INTO saved_person_flags (id, person_id, reason, flagged_by_user_id) VALUES (:id, :p, :r, :a)"),
                           {"id": flag_id, "p": person_id, "r": reason, "a": actor})
        _event(connection, person_id, actor, "flagged", {"flag_id": flag_id})


def clear_flag(owner: str | None, actor: str, person_id: str) -> None:
    with agencies.application_engine().begin() as connection:
        _require_flags(connection)
        _live(connection, owner, person_id)
        if not _clear_flag(connection, actor, person_id):
            raise PeopleError(404, "flag_not_found", "This person isn't flagged.")
        _event(connection, person_id, actor, "flag_cleared", {})


def add_note(owner: str | None, actor: str, person_id: str, note: str) -> None:
    with agencies.application_engine().begin() as connection:
        _require_flags(connection)
        _live(connection, owner, person_id)
        note_id = str(uuid4())
        connection.execute(text("INSERT INTO saved_person_notes (id, person_id, note, created_by_user_id) VALUES (:id, :p, :n, :a)"),
                           {"id": note_id, "p": person_id, "n": note, "a": actor})
        _event(connection, person_id, actor, "note_added", {"note_id": note_id})


def notes(owner: str | None, person_id: str) -> list[dict[str, Any]]:
    """The person's notes, newest first."""
    with agencies.application_engine().begin() as connection:
        _require_flags(connection)
        load(connection, owner, person_id)
        rows = connection.execute(text("SELECT id, note, created_by_user_id, created_at FROM saved_person_notes"
                                       " WHERE person_id = :p ORDER BY created_at DESC"), {"p": person_id}).mappings().all()
    return [dict(row) for row in rows]


def _move_flags_and_notes(connection, actor: str, source_id: str, target_id: str) -> None:
    """On a merge: notes and flag history move to the kept record, so a restriction is never lost. When both are
    flagged, the kept record's own flag stays open."""
    if not flags_available(connection):
        return
    both = connection.scalar(text("SELECT count(*) FROM saved_person_flags WHERE person_id IN (:s, :t) AND cleared_at IS NULL"),
                             {"s": source_id, "t": target_id}) == 2
    if both:
        _clear_flag(connection, actor, source_id)
    for table in ("saved_person_flags", "saved_person_notes"):
        connection.execute(text(f"UPDATE {table} SET person_id = :t WHERE person_id = :s"), {"t": target_id, "s": source_id})


def load(connection, owner: str | None, person_id: str, lock: bool = False) -> Person:
    if lock:
        connection.execute(text("SELECT 1 FROM saved_people WHERE id = :id FOR UPDATE"), {"id": person_id})
    found = _people(connection, f"p.id = :id AND {not_archived('p')} AND {_owner_clause('p.owner_agency_id')}", {"id": person_id, "owner": owner})
    if not found:
        raise PeopleError(404, "person_not_found", "Saved person not found.")
    return found[0]


def find_document(connection, owner: str | None, document: DocumentInput) -> tuple[Person, Document] | None:
    row = connection.execute(
        text("SELECT person_id, id FROM saved_person_documents WHERE coalesce(owner_agency_id, '') = coalesce(:owner, '')"
             " AND id_type = :t AND document_country = :c AND document_number_normalized = :n AND removed_at IS NULL"),
        {"owner": owner, "t": document.id_type, "c": document.document_country, "n": document.normalized},
    ).mappings().one_or_none()
    if row is None:
        return None
    person = load(connection, owner, row["person_id"])
    return person, next(doc for doc in person.documents if doc.id == row["id"])


def possible_duplicates(connection, owner: str | None, first: str, last: str, birth: date | None,
                        email: str | None = None, phone: str | None = None, exclude: str | None = None) -> list[tuple[Person, str]]:
    """Live people of this owner with the same name and date of birth, or the same email or phone."""
    found: list[tuple[Person, str]] = []
    if birth is not None:
        for person in _people(connection, f"{_owner_clause('p.owner_agency_id')} AND p.merged_into_id IS NULL AND {not_archived('p')} AND p.date_of_birth = :dob"
                              " AND lower(p.first_name) = lower(:first) AND lower(p.last_name) = lower(:last)",
                              {"owner": owner, "dob": birth, "first": first.strip(), "last": last.strip()}):
            found.append((person, "same_name_and_birth_date"))
    if email:
        found += [(p, "same_email") for p in _people(connection, f"{_owner_clause('p.owner_agency_id')} AND p.merged_into_id IS NULL AND {not_archived('p')}"
                                                     " AND p.email_normalized = :email", {"owner": owner, "email": email})]
    if phone:
        found += [(p, "same_phone") for p in _people(connection, f"{_owner_clause('p.owner_agency_id')} AND p.merged_into_id IS NULL AND {not_archived('p')}"
                                                     " AND p.phone_normalized = :phone", {"owner": owner, "phone": phone})]
    seen, unique = set(), []
    for person, reason in found:
        if person.id not in seen and person.id != exclude:
            seen.add(person.id)
            unique.append((person, reason))
    return unique


def _insert_person(connection, owner: str | None, actor: str | None, values: dict[str, Any]) -> str:
    person_id = str(uuid4())
    connection.execute(
        text("INSERT INTO saved_people (id, owner_agency_id, title, first_name, last_name, date_of_birth, nationality, phone_code, phone,"
             " phone_normalized, email, email_normalized, created_by_user_id, passport_single_name, father_husband_name, other_names, name_note)"
             " VALUES (:id, :owner, :title, :first_name, :last_name, :date_of_birth, :nationality, :phone_code, :phone, :phone_n, :email, :email_n,"
             " :actor, :passport_single_name, :father_husband_name, :other_names, :name_note)"),
        {"id": person_id, "owner": owner, "actor": actor, **{k: values.get(k) for k in PERSON_FIELDS},
         "passport_single_name": bool(values.get("passport_single_name")),
         "phone_n": pii.normalize_phone(values.get("phone_code"), values.get("phone")), "email_n": pii.normalize_email(values.get("email"))},
    )
    return person_id


def _insert_document(connection, owner: str | None, actor: str | None, person_id: str, document: DocumentInput) -> str:
    document_id = str(uuid4())
    connection.execute(
        text("INSERT INTO saved_person_documents (id, person_id, owner_agency_id, id_type, document_country, document_number,"
             " document_number_normalized, document_expiry, document_issue_date, created_by_user_id)"
             " VALUES (:id, :p, :owner, :t, :c, :n, :nn, :e, :issued, :actor)"),
        {"id": document_id, "p": person_id, "owner": owner, "t": document.id_type, "c": document.document_country,
         "n": document.document_number.strip(), "nn": document.normalized, "e": document.document_expiry,
         "issued": document.document_issue_date, "actor": actor},
    )
    return document_id


def _check_document_free(connection, owner: str | None, document: DocumentInput, first: str, last: str, birth: date | None,
                         person_id: str | None = None) -> tuple[Person, Document] | None:
    """The person already holding this document, if it is the same person; 409 if it's someone else."""
    held = find_document(connection, owner, document)
    if held is None:
        return None
    person, _doc = held
    if person_id is not None and person.id == person_id:
        return held
    if person_id is None and same_person(person, first, last, birth):
        return held
    raise PeopleError(409, "document_belongs_to_another_person", "This document number is already saved for a different person.")


# ---------- endpoints ----------

def search(owner: str | None, q: str, limit: int = 20, filters: PeopleFilters | None = None) -> list[Person]:
    """Exact full document number first, then phone or email, then name prefix. Merged people excluded."""
    q = q.strip()
    results: list[Person] = []
    with agencies.application_engine().begin() as connection:
        extra, filtered = _filter_clause(connection, filters)
        live = f"{_owner_clause('p.owner_agency_id')} AND p.merged_into_id IS NULL AND {not_archived('p')}{extra}"
        numbers = {pii.normalize_document(q), pii.normalize_document(q, "NATI", "PAK")} - {""}
        if numbers:
            results += _people(connection, f"{live} AND p.id IN (SELECT person_id FROM saved_person_documents WHERE removed_at IS NULL"
                               " AND coalesce(owner_agency_id, '') = coalesce(:owner, '') AND document_number_normalized = ANY(:numbers))",
                               {"owner": owner, "numbers": list(numbers), **filtered}, "document")
        email = pii.normalize_email(q) if "@" in q else None
        digits = "".join(ch for ch in q if ch.isdigit())
        if email:
            results += _people(connection, f"{live} AND p.email_normalized = :email", {"owner": owner, "email": email, **filtered}, "contact")
        elif len(digits) >= 7 and len(digits) == len(q.replace(" ", "").replace("+", "").replace("-", "")):
            results += _people(connection, f"{live} AND (p.phone_normalized = :phone OR p.phone_normalized LIKE :suffix)",
                               {"owner": owner, "phone": digits.lstrip("0"), "suffix": "%" + digits.lstrip("0"), **filtered}, "contact")
        words = q.lower().split()
        if words and not email:
            if len(words) == 1:
                where, params = "(lower(p.first_name) LIKE :w OR lower(p.last_name) LIKE :w)", {"w": words[0] + "%"}
            else:
                where = "((lower(p.first_name) LIKE :a AND lower(p.last_name) LIKE :b) OR (lower(p.last_name) LIKE :a AND lower(p.first_name) LIKE :b))"
                params = {"a": words[0] + "%", "b": " ".join(words[1:]) + "%"}
            results += _people(connection, f"{live} AND {where} ORDER BY p.last_name, p.first_name LIMIT :limit", {"owner": owner, **params, "limit": limit, **filtered}, "name")
    seen, unique = set(), []
    for person in results:
        if person.id not in seen:
            seen.add(person.id)
            unique.append(person)
    return unique[:limit]


def _like(text_: str) -> str:
    """A LIKE pattern part with the user's % and _ taken literally."""
    return text_.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


def typeahead(owner: str | None, q: str, kind: str, limit: int = 8) -> list[Person]:
    """Live search for the hold form, from 2 characters. kind "customer": name, phone, email or document number;
    "traveler": name or document number. Name: partial and case-insensitive on the given name, the surname and the
    full name ("usm" and "tariq" both find Usman Tariq). Document number: prefix of the normalised number. Phone and
    email: contains. Order: document, then contact, then names that start with the text, then other name matches."""
    q = " ".join(q.split())
    if len(q) < 2:
        return []
    live = f"{_owner_clause('p.owner_agency_id')} AND p.merged_into_id IS NULL AND {not_archived('p')}"
    results: list[Person] = []
    with agencies.application_engine().begin() as connection:
        numbers = {pii.normalize_document(q), pii.normalize_document(q, "NATI", "PAK")} - {""}
        if numbers:
            results += _people(connection, f"{live} AND p.id IN (SELECT person_id FROM saved_person_documents WHERE removed_at IS NULL"
                               " AND coalesce(owner_agency_id, '') = coalesce(:owner, '') AND (" +
                               " OR ".join(f"document_number_normalized LIKE :n{i} ESCAPE '\\'" for i in range(len(numbers))) + "))"
                               " ORDER BY p.last_name, p.first_name LIMIT :limit",
                               {"owner": owner, "limit": limit, **{f"n{i}": _like(n) + "%" for i, n in enumerate(sorted(numbers))}}, "document")
        if kind == "customer":
            digits = "".join(ch for ch in q if ch.isdigit())
            contact = []
            if " " not in q:
                contact.append(("p.email_normalized LIKE :email ESCAPE '\\'", {"email": "%" + _like(q.lower()) + "%"}))
            if len(digits) >= 3:
                contact.append(("p.phone_normalized LIKE :phone ESCAPE '\\'", {"phone": "%" + digits.lstrip("0") + "%"}))
            if contact:
                where = " OR ".join(clause for clause, _ in contact)
                params = {k: v for _, values in contact for k, v in values.items()}
                results += _people(connection, f"{live} AND ({where}) ORDER BY p.last_name, p.first_name LIMIT :limit",
                                   {"owner": owner, "limit": limit, **params}, "contact")
        full = "(p.first_name || ' ' || p.last_name)"
        results += _people(connection,
                           f"{live} AND (p.first_name ILIKE :any ESCAPE '\\' OR p.last_name ILIKE :any ESCAPE '\\' OR {full} ILIKE :any ESCAPE '\\')"
                           f" ORDER BY (p.first_name ILIKE :start ESCAPE '\\' OR p.last_name ILIKE :start ESCAPE '\\' OR {full} ILIKE :start ESCAPE '\\') DESC,"
                           " p.last_name, p.first_name LIMIT :limit",
                           {"owner": owner, "limit": limit, "any": "%" + _like(q) + "%", "start": _like(q) + "%"}, "name")
    seen, unique = set(), []
    for person in results:
        if person.id not in seen:
            seen.add(person.id)
            unique.append(person)
    return unique[:limit]


def recent(owner: str | None, limit: int = 50, filters: PeopleFilters | None = None) -> list[Person]:
    """The most recent saved people, for the register's first page: latest booking first (people
    never booked last), then the most recently saved or edited. Merged people excluded."""
    with agencies.application_engine().begin() as connection:
        extra, filtered = _filter_clause(connection, filters)
        live = f"{_owner_clause('p.owner_agency_id')} AND p.merged_into_id IS NULL AND {not_archived('p')}{extra}"
        return _people(connection, f"{live} ORDER BY last_booking_at DESC NULLS LAST, p.updated_at DESC, p.id LIMIT :limit",
                       {"owner": owner, "limit": limit, **filtered})


def get(owner: str | None, person_id: str) -> tuple[Person, list[dict[str, Any]]]:
    with agencies.application_engine().begin() as connection:
        person = load(connection, owner, person_id)
        bookings = connection.execute(
            text("SELECT r.*, ARRAY(SELECT x.ticket_number FROM booking_travelers x WHERE x.booking_id = r.id AND x.ticket_number IS NOT NULL"
                 " ORDER BY x.position) AS ticket_numbers FROM ("
                 "SELECT b.id, b.reference AS booking_id, b.created_at, 'customer' AS role FROM booking_customers c JOIN bookings b ON b.id = c.booking_id"
                 " WHERE c.person_id = :p UNION ALL SELECT b.id, b.reference, b.created_at, 'traveler' FROM booking_travelers t"
                 " JOIN bookings b ON b.id = t.booking_id WHERE t.person_id = :p) r ORDER BY r.created_at DESC"),
            {"p": person_id},
        ).mappings().all()
    return person, [{key: value for key, value in row.items() if key != "id"} for row in bookings]


def _create_in(connection, owner: str | None, actor: str, values: dict[str, Any], document: DocumentInput | None,
               choice: str | None, choice_person_id: str | None, source: dict[str, Any] | None = None) -> tuple[str, str | None, str]:
    """The duplicate rules and checks shared by POST /customers and resolving a hold's needs_choice.
    Returns (person_id, document_id, outcome): created, existing, or added_to_existing."""
    source = source or {}
    if document is not None:
        held = _check_document_free(connection, owner, document, values["first_name"], values["last_name"], values.get("date_of_birth"))
        if held is not None:
            return held[0].id, held[1].id, "existing"
    if choice is None:
        duplicates = possible_duplicates(connection, owner, values["first_name"], values["last_name"], values.get("date_of_birth"),
                                         pii.normalize_email(values.get("email")), pii.normalize_phone(values.get("phone_code"), values.get("phone")))
        if duplicates:
            raise PeopleError(409, "possible_duplicate", "A saved person looks like the same person. Choose: add to that person, or keep separate.",
                              duplicate=duplicates[0][0], reason=duplicates[0][1])
    if choice == "add_to_existing":
        if not choice_person_id:
            raise PeopleError(422, "person_required", "Choose the saved person to add to.")
        target = load(connection, owner, choice_person_id, lock=True)
        if target.merged_into_id:
            raise PeopleError(409, "person_merged", "That person was merged into another record.", merged_into_id=target.merged_into_id)
        document_id = _insert_document(connection, owner, actor, target.id, document) if document is not None else None
        _event(connection, target.id, actor, "duplicate_choice", {"choice": choice, "documents_added": int(document is not None), **source})
        return target.id, document_id, "added_to_existing"
    person_id = _insert_person(connection, owner, actor, values)
    document_id = _insert_document(connection, owner, actor, person_id, document) if document is not None else None
    _event(connection, person_id, actor, "created", {"fields": sorted(k for k in PERSON_FIELDS if values.get(k)), "documents": int(document is not None), **source})
    if choice == "keep_separate" and choice_person_id:
        _event(connection, person_id, actor, "duplicate_choice", {"choice": choice, "other_person_id": choice_person_id, **source})
    return person_id, document_id, "created"


def create(owner: str | None, actor: str, values: dict[str, Any], document: DocumentInput | None,
           choice: str | None = None, choice_person_id: str | None = None, more: tuple[DocumentInput, ...] = ()) -> tuple[Person, str]:
    """Create a person (and document). Returns (person, outcome): created, existing, or added_to_existing.
    more (issue 316: an ID card and a passport on one Add Customer): saved on the same person in the same step; one held
    by someone else refuses the whole save (409 document_belongs_to_another_person), so nothing is half saved."""
    with agencies.application_engine().begin() as connection:
        person_id, _document_id, outcome = _create_in(connection, owner, actor, values, document, choice, choice_person_id)
        for extra in more:
            person = load(connection, owner, person_id, lock=True)
            if _check_document_free(connection, owner, extra, person.first_name, person.last_name, person.date_of_birth, person_id=person_id):
                continue  # already saved for this person
            document_id = _insert_document(connection, owner, actor, person_id, extra)
            _event(connection, person_id, actor, "document_added", {"document_id": document_id, "id_type": extra.id_type})
        return load(connection, owner, person_id), outcome


def update(owner: str | None, actor: str, person_id: str, changes: dict[str, Any]) -> Person:
    with agencies.application_engine().begin() as connection:
        person = load(connection, owner, person_id, lock=True)
        if person.merged_into_id:
            raise PeopleError(409, "person_merged", "That person was merged into another record.", merged_into_id=person.merged_into_id)
        changes = {k: v for k, v in changes.items() if not (k == "passport_single_name" and v is None)}
        problem = name_problem(changes.get("first_name", person.first_name), changes.get("last_name", person.last_name),
                               changes.get("passport_single_name", person.passport_single_name))
        if problem:
            raise PeopleError(422, "name_invalid", problem)
        _apply(connection, person, changes)
        _event(connection, person_id, actor, "edited", {"fields": sorted(changes)})
        return load(connection, owner, person_id)


def _apply(connection, person: Person, changes: dict[str, Any]) -> None:
    if not changes:
        return
    values = {k: getattr(person, k) for k in PERSON_FIELDS} | changes
    connection.execute(
        text("UPDATE saved_people SET title = :title, first_name = :first_name, last_name = :last_name, date_of_birth = :date_of_birth,"
             " nationality = :nationality, phone_code = :phone_code, phone = :phone, phone_normalized = :phone_n, email = :email,"
             " email_normalized = :email_n, passport_single_name = :passport_single_name, father_husband_name = :father_husband_name,"
             " other_names = :other_names, name_note = :name_note, updated_at = now(), revision = revision + 1 WHERE id = :id"),
        {**values, "id": person.id, "phone_n": pii.normalize_phone(values["phone_code"], values["phone"]), "email_n": pii.normalize_email(values["email"])},
    )


def add_document(owner: str | None, actor: str, person_id: str, document: DocumentInput) -> Person:
    with agencies.application_engine().begin() as connection:
        person = load(connection, owner, person_id, lock=True)
        if person.merged_into_id:
            raise PeopleError(409, "person_merged", "That person was merged into another record.", merged_into_id=person.merged_into_id)
        if _check_document_free(connection, owner, document, person.first_name, person.last_name, person.date_of_birth, person_id=person_id):
            raise PeopleError(409, "document_already_saved", "This document is already saved for this person.")
        document_id = _insert_document(connection, owner, actor, person_id, document)
        _event(connection, person_id, actor, "document_added", {"document_id": document_id, "id_type": document.id_type})
        return load(connection, owner, person_id)


def edit_document(owner: str | None, actor: str, person_id: str, document_id: str, document: DocumentInput) -> Person:
    """Issue #12: correct or renew a saved document. Same type, country and number: the expiry and issue date are updated in place. A
    new number (e.g. a renewed passport): the old document is kept for past bookings (removed from use) and the new one
    added, in one step. Never another person's document."""
    with agencies.application_engine().begin() as connection:
        person = load(connection, owner, person_id, lock=True)
        if person.merged_into_id:
            raise PeopleError(409, "person_merged", "That person was merged into another record.", merged_into_id=person.merged_into_id)
        old = next((doc for doc in person.documents if doc.id == document_id), None)
        if old is None:
            raise PeopleError(404, "document_not_found", "Document not found for this person.")
        held = _check_document_free(connection, owner, document, person.first_name, person.last_name, person.date_of_birth, person_id=person_id)
        if held is not None and held[1].id != document_id:
            raise PeopleError(409, "document_already_saved", "This document is already saved for this person.")
        if held is not None:  # the same document: only the dates (and the number's spacing) change
            connection.execute(text("UPDATE saved_person_documents SET document_number = :n, document_expiry = :e, document_issue_date = :issued"
                                    " WHERE id = :d"),
                               {"n": document.document_number.strip(), "e": document.document_expiry,
                                "issued": document.document_issue_date, "d": document_id})
            new_id = document_id
        else:
            connection.execute(text("UPDATE saved_person_documents SET removed_at = now() WHERE id = :d"), {"d": document_id})
            new_id = _insert_document(connection, owner, actor, person_id, document)
        _event(connection, person_id, actor, "document_edited", {"document_id": document_id, "new_document_id": new_id,
                                                                 "id_type": document.id_type, "replaced": new_id != document_id})
        return load(connection, owner, person_id)


def remove_document(owner: str | None, actor: str, person_id: str, document_id: str) -> Person:
    with agencies.application_engine().begin() as connection:
        load(connection, owner, person_id, lock=True)
        removed = connection.execute(
            text("UPDATE saved_person_documents SET removed_at = now() WHERE id = :d AND person_id = :p AND removed_at IS NULL"),
            {"d": document_id, "p": person_id},
        ).rowcount
        if not removed:
            raise PeopleError(404, "document_not_found", "Document not found for this person.")
        _event(connection, person_id, actor, "document_removed", {"document_id": document_id})
        return load(connection, owner, person_id)


def merge(owner: str | None, actor: str, source_id: str, target_id: str, reason: str) -> Person:
    """Move the source's documents and booking links to the target; the source is marked merged. Logged on both."""
    if source_id == target_id:
        raise PeopleError(422, "same_person", "Choose two different people to merge.")
    with agencies.application_engine().begin() as connection:
        source, target = load(connection, owner, source_id, lock=True), load(connection, owner, target_id, lock=True)
        if source.merged_into_id or target.merged_into_id:
            raise PeopleError(409, "person_merged", "One of these people was already merged.")
        moved = 0
        for doc in source.documents:
            duplicate = next((d for d in target.documents if (d.id_type, d.document_country) == (doc.id_type, doc.document_country)
                              and pii.normalize_document(d.document_number, d.id_type, d.document_country)
                              == pii.normalize_document(doc.document_number, doc.id_type, doc.document_country)), None)
            if duplicate:
                connection.execute(text("UPDATE saved_person_documents SET removed_at = now() WHERE id = :d"), {"d": doc.id})
                connection.execute(text("UPDATE booking_travelers SET document_id = :new WHERE document_id = :old"), {"new": duplicate.id, "old": doc.id})
            else:
                connection.execute(text("UPDATE saved_person_documents SET person_id = :t WHERE id = :d"), {"t": target_id, "d": doc.id})
                moved += 1
        links = sum(connection.execute(text(f"UPDATE {table} SET person_id = :t WHERE person_id = :s"), {"t": target_id, "s": source_id}).rowcount
                    for table in ("booking_customers", "booking_travelers"))
        _move_flags_and_notes(connection, actor, source_id, target_id)
        connection.execute(text("UPDATE saved_people SET merged_into_id = :t, updated_at = now(), revision = revision + 1 WHERE id = :s"),
                           {"t": target_id, "s": source_id})
        _event(connection, source_id, actor, "merged_into", {"other_person_id": target_id, "reason": reason})
        _event(connection, target_id, actor, "merged_from", {"other_person_id": source_id, "reason": reason, "documents_moved": moved, "booking_links_moved": links})
        return load(connection, owner, target_id)


def events(owner: str | None, person_id: str) -> list[dict[str, Any]]:
    with agencies.application_engine().begin() as connection:
        load(connection, owner, person_id)
        rows = connection.execute(text("SELECT action, actor_user_id, details, created_at FROM saved_person_events WHERE person_id = :p ORDER BY created_at"),
                                  {"p": person_id}).mappings().all()
    return [dict(row) for row in rows]


def backfill(connection) -> dict[str, int]:
    """Idempotent: saved customers for booking customers with an email and no link yet (same SQL as migration 0017)."""
    before = connection.scalar(text("SELECT count(*) FROM saved_people"))
    connection.execute(text(BACKFILL_SQL))
    after = connection.scalar(text("SELECT count(*) FROM saved_people"))
    linked = connection.scalar(text("SELECT count(*) FROM booking_customers WHERE person_id IS NOT NULL"))
    return {"created": after - before, "linked_booking_customers": linked}


# ---------- resolving a hold's needs_choice from the booking's own copy ----------

def booking_copy(connection, owner: str | None, reference: str, role: str, position: int) -> tuple[str, dict[str, Any], DocumentInput | None]:
    """(booking id, person values, document) read from the booking's own customer or traveler row, locked.
    404 when the booking isn't in the caller's scope or has no such row; 409 when the row is already linked."""
    booking_id = connection.scalar(text(f"SELECT id FROM bookings WHERE reference = :r AND {_owner_clause('agency_id')}"),
                                   {"r": reference, "owner": owner})
    if booking_id is None:
        raise PeopleError(404, "booking_not_found", "Booking not found.")
    if role == "customer":
        row = connection.execute(
            text("SELECT first_name, last_name, phone_code, phone, email, person_id FROM booking_customers WHERE booking_id = :b FOR UPDATE"),
            {"b": booking_id}).mappings().one_or_none() if position == 0 else None
    else:
        row = connection.execute(
            text("SELECT title, first_name, last_name, date_of_birth, nationality, id_type, document_country, document_number, document_expiry,"
                 " person_id FROM booking_travelers WHERE booking_id = :b AND position = :p FOR UPDATE"),
            {"b": booking_id, "p": position}).mappings().one_or_none()
    if row is None:
        raise PeopleError(404, "booking_person_not_found", f"This booking has no {role} at that position.")
    if row["person_id"] is not None:
        raise PeopleError(409, "already_linked", f"This booking's {role} is already linked to a saved person.", person_id=row["person_id"])
    values = {k: row[k] for k in PERSON_FIELDS if k in row}
    document = None
    if role == "traveler" and row["document_number"]:
        document = DocumentInput(row["id_type"], row["document_country"], row["document_number"], row["document_expiry"])
    return booking_id, values, document


def resolve_from_booking(owner: str | None, actor: str, reference: str, role: str, position: int, choice: str,
                         choice_person_id: str | None, validate=None) -> tuple[Person, str]:
    """Apply the duplicate choice for one person of a booking, using the booking's own copy (the browser
    sends no identity values), then link the booking row. Same rules and checks as create()."""
    with agencies.application_engine().begin() as connection:
        booking_id, values, document = booking_copy(connection, owner, reference, role, position)
        if validate is not None:
            validate(values, document)
        source = {"source": "booking", "booking_id": reference, "role": role, **({"position": position} if role == "traveler" else {})}
        person_id, document_id, outcome = _create_in(connection, owner, actor, values, document, choice, choice_person_id, source)
        if role == "traveler":
            _link_traveler(connection, booking_id, position, person_id, document_id)
        else:
            connection.execute(text("UPDATE booking_customers SET person_id = :p WHERE booking_id = :b"), {"p": person_id, "b": booking_id})
        _event(connection, person_id, actor, "linked_to_booking", source)
        return load(connection, owner, person_id), outcome


# ---------- holds ----------

@dataclass
class SavedTraveler:
    """A saved person's identity, loaded on the server for a hold (never sent to the browser)."""

    person_id: str
    document_id: str | None
    title: str | None
    first_name: str
    last_name: str
    date_of_birth: date | None
    nationality: str | None
    id_type: str | None
    document_number: str | None
    document_country: str | None
    document_expiry: date | None
    passport_single_name: bool = False


def load_for_hold(owner: str | None, person_id: str, document_id: str | None) -> SavedTraveler:
    with agencies.application_engine().begin() as connection:
        person = load(connection, owner, person_id)
    if person.merged_into_id:
        raise PeopleError(409, "person_merged", "That saved person was merged into another record.", merged_into_id=person.merged_into_id)
    if document_id is not None:
        document = next((d for d in person.documents if d.id == document_id), None)
        if document is None:
            raise PeopleError(422, "document_not_found", "That document isn't saved for this person.")
    elif len(person.documents) == 1:
        document = person.documents[0]
    else:
        raise PeopleError(422, "document_required", "Choose which saved document to use." if person.documents
                          else "This saved person has no document. Add one first.")
    return SavedTraveler(person.id, document.id, person.title, person.first_name, person.last_name, person.date_of_birth, person.nationality,
                         document.id_type, document.document_number, document.document_country, document.document_expiry,
                         person.passport_single_name)


def load_contact(owner: str | None, person_id: str) -> Person:
    with agencies.application_engine().begin() as connection:
        person = load(connection, owner, person_id)
    if person.merged_into_id:
        raise PeopleError(409, "person_merged", "That saved person was merged into another record.", merged_into_id=person.merged_into_id)
    return person


@dataclass
class HoldTraveler:
    position: int
    first_name: str
    last_name: str
    title: str | None
    date_of_birth: date | None
    nationality: str | None
    document: DocumentInput | None
    person_id: str | None = None      # already linked (traveler_id)
    document_id: str | None = None
    save: bool = True


@dataclass
class HoldCustomer:
    first_name: str
    last_name: str
    phone_code: str
    phone: str
    email: str
    person_id: str | None = None      # contact.customer_id
    save: bool = True
    document: DocumentInput | None = None  # the customer's own document (Group Ticketing customer card)
    match_contact: bool = False       # also match by phone or email: Group Ticketing, and requests that carry no document


@dataclass
class SaveOutcome:
    role: str                          # customer or traveler
    position: int | None
    status: str                        # saved, linked, updated, needs_choice, conflict, not_saved, skipped
    person_id: str | None = None
    document_id: str | None = None
    duplicate: Person | None = None
    reason: str | None = None
    code: str | None = None


def _link_traveler(connection, booking_id: str, position: int, person_id: str, document_id: str | None) -> None:
    connection.execute(text("UPDATE booking_travelers SET person_id = :p, document_id = :d WHERE booking_id = :b AND position = :pos"),
                       {"p": person_id, "d": document_id, "b": booking_id, "pos": position})


def _save_traveler(connection, owner: str | None, actor: str, reference: str, booking_id: str, traveler: HoldTraveler) -> SaveOutcome:
    if traveler.person_id:
        return SaveOutcome("traveler", traveler.position, "linked", traveler.person_id, traveler.document_id)
    values = {"title": traveler.title, "first_name": traveler.first_name, "last_name": traveler.last_name,
              "date_of_birth": traveler.date_of_birth, "nationality": traveler.nationality}
    if traveler.document is not None:
        held = find_document(connection, owner, traveler.document)
        if held is not None:
            person, document = held
            if not same_person(person, traveler.first_name, traveler.last_name, traveler.date_of_birth):
                return SaveOutcome("traveler", traveler.position, "conflict", code="document_belongs_to_another_person")
            if traveler.document.document_expiry and traveler.document.document_expiry != document.document_expiry:
                connection.execute(text("UPDATE saved_person_documents SET document_expiry = :e WHERE id = :d"),
                                   {"e": traveler.document.document_expiry, "d": document.id})
            _apply(connection, person, _filled(person, {k: values[k] for k in ("title", "date_of_birth", "nationality")}))
            _link_traveler(connection, booking_id, traveler.position, person.id, document.id)
            _event(connection, person.id, actor, "linked_to_booking", {"booking_id": reference, "position": traveler.position, "role": "traveler"})
            return SaveOutcome("traveler", traveler.position, "linked", person.id, document.id)
    duplicates = possible_duplicates(connection, owner, traveler.first_name, traveler.last_name, traveler.date_of_birth)
    if duplicates:
        return SaveOutcome("traveler", traveler.position, "needs_choice", duplicate=duplicates[0][0], reason=duplicates[0][1], code="possible_duplicate")
    person_id = _insert_person(connection, owner, actor, values)
    document_id = _insert_document(connection, owner, actor, person_id, traveler.document) if traveler.document else None
    _link_traveler(connection, booking_id, traveler.position, person_id, document_id)
    _event(connection, person_id, actor, "created", {"source": "hold", "booking_id": reference, "position": traveler.position,
                                                     "documents": int(document_id is not None)})
    return SaveOutcome("traveler", traveler.position, "saved", person_id, document_id)


def _filled(person: Person, values: dict[str, Any]) -> dict[str, Any]:
    """Only the values the saved record lacks (a stored value is never replaced or blanked here)."""
    return {k: v for k, v in values.items() if v and not getattr(person, k)}


def _newer(person: Person, values: dict[str, Any]) -> dict[str, Any]:
    """Non-empty values that differ from the saved record (an empty value never blanks a stored one)."""
    return {k: v for k, v in values.items() if v and (pii.normalize_email(v) != pii.normalize_email(getattr(person, k))
                                                     if k == "email" else v != getattr(person, k))}


def _add_customer_document(connection, owner: str | None, actor: str, person: Person, document: DocumentInput | None) -> bool:
    """The customer's own document, added to their record when no saved person holds it yet."""
    if document is None or find_document(connection, owner, document) is not None:
        return False
    _insert_document(connection, owner, actor, person.id, document)
    return True


def _save_customer(connection, owner: str | None, actor: str, reference: str, booking_id: str, customer: HoldCustomer,
                   travelers: list[tuple[HoldTraveler, SaveOutcome]]) -> SaveOutcome:
    contact = {"phone_code": customer.phone_code, "phone": customer.phone, "email": customer.email}
    if customer.person_id:
        # A picked saved customer: newer non-empty phone or email typed for this booking update the record.
        person = load(connection, owner, customer.person_id, lock=True)
        changed = _newer(person, contact)
        if changed.keys() & {"phone_code", "phone"}:
            changed |= {"phone_code": customer.phone_code, "phone": customer.phone}  # a phone is its code and number together
        _apply(connection, person, changed)
        document_added = _add_customer_document(connection, owner, actor, person, customer.document)
        connection.execute(text("UPDATE booking_customers SET person_id = :p WHERE booking_id = :b"), {"p": person.id, "b": booking_id})
        _event(connection, person.id, actor, "linked_to_booking", {"booking_id": reference, "role": "customer", "fields_updated": sorted(changed),
                                                                    "documents_added": int(document_added)})
        return SaveOutcome("customer", None, "updated" if changed or document_added else "linked", person.id)
    # The customer is one of this booking's travelers (same name, saved or linked just now): that is the same
    # person. Link it and add the phone, email and document; a phone or email shared with someone else
    # (e.g. a family number) is no reason to stop.
    traveler_person = next((outcome.person_id for traveler, outcome in travelers if outcome.status in ("saved", "linked") and outcome.person_id
                            and _same_name(traveler.first_name, customer.first_name) and _same_name(traveler.last_name, customer.last_name)), None)
    if traveler_person is not None:
        return _link_customer(connection, owner, actor, reference, booking_id, traveler_person, contact, customer.document)
    if customer.match_contact:
        matches = possible_duplicates(connection, owner, customer.first_name, customer.last_name, None,
                                      pii.normalize_email(customer.email), pii.normalize_phone(customer.phone_code, customer.phone))
        same = [p for p, _ in matches if _same_name(p.first_name, customer.first_name) and _same_name(p.last_name, customer.last_name)]
        if matches and not same:
            return SaveOutcome("customer", None, "needs_choice", duplicate=matches[0][0], reason=matches[0][1], code="possible_duplicate")
        if same:
            return _link_customer(connection, owner, actor, reference, booking_id, same[0].id, contact, customer.document)
    elif customer.document is not None and (held := find_document(connection, owner, customer.document)) is not None:
        # travelian#538: an existing customer is found by passport or CNIC only. Many customers share the agency's
        # default phone and email, so those never match.
        person = held[0]
        if not (_same_name(person.first_name, customer.first_name) and _same_name(person.last_name, customer.last_name)):
            return SaveOutcome("customer", None, "conflict", code="document_belongs_to_another_person")
        return _link_customer(connection, owner, actor, reference, booking_id, person.id, contact, customer.document)
    person_id = _insert_person(connection, owner, actor, {"first_name": customer.first_name, "last_name": customer.last_name, **contact})
    documents = int(_add_customer_document(connection, owner, actor, load(connection, owner, person_id), customer.document))
    _event(connection, person_id, actor, "created", {"source": "hold", "booking_id": reference, "role": "customer",
                                                     "fields": sorted(k for k, v in contact.items() if v), "documents": documents})
    connection.execute(text("UPDATE booking_customers SET person_id = :p WHERE booking_id = :b"), {"p": person_id, "b": booking_id})
    return SaveOutcome("customer", None, "saved", person_id)


def _link_customer(connection, owner: str | None, actor: str, reference: str, booking_id: str, person_id: str,
                   contact: dict[str, Any], document: DocumentInput | None) -> SaveOutcome:
    """Link the booking's customer to an existing person and add what the record lacks (never blanking a value)."""
    person = load(connection, owner, person_id, lock=True)
    missing = _filled(person, contact)
    if missing.keys() & {"phone_code", "phone"}:
        missing |= {k: contact[k] for k in ("phone_code", "phone") if contact.get(k)}
    _apply(connection, person, missing)
    document_added = _add_customer_document(connection, owner, actor, person, document)
    connection.execute(text("UPDATE booking_customers SET person_id = :p WHERE booking_id = :b"), {"p": person_id, "b": booking_id})
    _event(connection, person_id, actor, "linked_to_booking", {"booking_id": reference, "role": "customer", "fields_updated": sorted(missing),
                                                               "documents_added": int(document_added)})
    return SaveOutcome("customer", None, "linked", person_id)


def save_from_hold(owner: str | None, actor: str, reference: str, customer: HoldCustomer, travelers: list[HoldTraveler]) -> list[SaveOutcome]:
    """After a hold is saved: create or link saved people. Each person in its own savepoint, so one
    problem never undoes the others; the caller never lets this fail the hold."""
    outcomes: list[SaveOutcome] = []
    with agencies.application_engine().begin() as connection:
        booking_id = connection.scalar(text("SELECT id FROM bookings WHERE reference = :r"), {"r": reference})
        pairs: list[tuple[HoldTraveler, SaveOutcome]] = []
        for traveler in travelers:
            if not traveler.save and not traveler.person_id:
                outcome = SaveOutcome("traveler", traveler.position, "skipped")
            else:
                try:
                    with connection.begin_nested():
                        outcome = _save_traveler(connection, owner, actor, reference, booking_id, traveler)
                except Exception:  # noqa: BLE001 - saving must never fail the hold
                    outcome = SaveOutcome("traveler", traveler.position, "not_saved", code="save_failed")
            pairs.append((traveler, outcome))
            outcomes.append(outcome)
        if customer.save or customer.person_id:
            try:
                with connection.begin_nested():
                    outcomes.insert(0, _save_customer(connection, owner, actor, reference, booking_id, customer, pairs))
            except Exception:  # noqa: BLE001
                outcomes.insert(0, SaveOutcome("customer", None, "not_saved", code="save_failed"))
        else:
            outcomes.insert(0, SaveOutcome("customer", None, "skipped"))
    return outcomes
