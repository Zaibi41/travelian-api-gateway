"""Saved customers and travelers (one kind of record: a person). Back office only (super_admin and
staff; agency and customer roles get 403, like the Bookings endpoints), in Travelian's own scope.

Search and detail return the stored values in full. Create, edit, documents and
resolving a hold's possible duplicate need manage_people; merge needs merge_people. Nothing is
ever merged automatically. Errors carry a stable code and no personal data.
"""

from calendar import monthrange
from datetime import date, datetime
from typing import Annotated, Literal
from zoneinfo import ZoneInfo

import logging

from fastapi import APIRouter, HTTPException, Path, Query, Response
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import JSONResponse
from pydantic import ValidationError

from dataclasses import dataclass

from fastapi import Depends

from app.api.routes.admin_dashboard import Viewer as BackOfficeOnly, _read_bookings
from app.core import pii
from app.core.config import settings
from app.core.authentication import AuthenticatedUser, require_authenticated_user
from app.core.agency_user import AGENCY_ROLES, AgencyViewer, agency_id_of, resolve_agency_viewer
from app.core.field_visibility import MANAGE_PEOPLE, MERGE_PEOPLE, NONE, BackOfficeUser
from app.db import saved_people as store
from app.db.bookings import BookingRow
from app.services import admin_bookings as bookings_service
from app.services.admin_dashboard import period_range
from app.schemas.admin_dashboard import Period
from app.schemas.customer_card import MOBILE_MESSAGE
from app.schemas.saved_people import (
    BookingPersonRole, DocumentInput, DuplicateChoice, MergeRequest, SavedDocument, SavedPersonBooking, SavedPersonCreate, SavedPersonCreated,
    SavedPersonDetail, SavedPersonEvent, SavedPersonSearch, SavedPersonSummary, SavedPersonUpdate,
    FlagInput, NoteInput, SavedPeopleCounts, SavedPersonFlag, SavedPersonNote,
)

router = APIRouter(
    prefix="/admin/customers",
    tags=["saved people"],
    responses={403: {"description": "Not back office, or missing the permission."}, 404: {"description": "No such person or document."}},
)
logger = logging.getLogger(__name__)
PersonId = Annotated[str, Path(min_length=8, max_length=36)]


AgencyPeopleViewer = AgencyViewer
AGENCY_PEOPLE_ROLES = AGENCY_ROLES


def _people_viewer(identity: AuthenticatedUser) -> BackOfficeUser:
    viewer = resolve_agency_viewer(identity)
    if isinstance(viewer, AgencyViewer):
        # Module access (Users > Roles) still decides view or edit per role; agency roles never see supplier fields.
        actions = frozenset({MANAGE_PEOPLE} | ({MERGE_PEOPLE} if viewer.role == "agency_owner" else set()))
        return AgencyViewer(user_id=viewer.user_id, role=viewer.role, visibility=NONE, actions=actions, agency_id=viewer.agency_id)
    return viewer


async def require_people_user(user: Annotated[AuthenticatedUser, Depends(require_authenticated_user)]) -> BackOfficeUser:
    return await run_in_threadpool(_people_viewer, user)


Viewer = Annotated[BackOfficeUser, Depends(require_people_user)]


def owner_of(viewer: BackOfficeUser) -> str | None:
    """Back-office users work in Travelian's own scope (owner None); agency users in their agency's."""
    return agency_id_of(viewer)


def _bookings_for(viewer: BackOfficeUser):
    agency_id = agency_id_of(viewer)
    if agency_id is None:
        return _read_bookings()
    from app.db import bookings as booking_store
    from app.db.bookings import BookingsUnavailable

    try:
        # Same filter as the agency dashboard: a supplier hold Travelian could not record is not a booking.
        return [row for row in booking_store.list_agency_dashboard_bookings(agency_id) if row.status != "hold_unrecorded"]
    except BookingsUnavailable:
        raise HTTPException(503, "Dashboard booking data is not available.") from None


def documents(person: store.Person, today: date | None = None) -> list[SavedDocument]:
    today = today or date.today()
    return [SavedDocument(id=d.id, id_type=d.id_type, document_country=d.document_country, document_number=d.document_number,
                          document_expiry=d.document_expiry, document_issue_date=d.document_issue_date,
                          document_validity=pii.document_validity(d.document_expiry, today))
            for d in person.documents]


def summary(person: store.Person) -> SavedPersonSummary:
    return SavedPersonSummary(
        id=person.id, title=person.title, first_name=person.first_name, last_name=person.last_name,
        date_of_birth=person.date_of_birth, nationality=person.nationality, passport_single_name=person.passport_single_name,
        father_husband_name=person.father_husband_name, other_names=person.other_names, name_note=person.name_note,
        phone=f"+{person.phone_code} {person.phone}" if person.phone_code and person.phone else person.phone or None, email=person.email,
        documents=documents(person), last_booking_at=person.last_booking_at, match=person.match,
        bookings_count=person.bookings_count, latest_note=person.latest_note, notes_count=person.notes_count,
        flag=SavedPersonFlag(reason=person.flag_reason, flagged_at=person.flagged_at, flagged_by_user_id=person.flagged_by_user_id)
        if person.flag_reason is not None else None,
    )


def history(bookings: list[dict], rows: list[BookingRow] | None, viewer: BackOfficeUser) -> list[SavedPersonBooking]:
    """Each linked booking with its PNR, route, statuses, tickets and price from the bookings table (cost and profit
    only with cost and margin). Without the bookings table the rows keep the booking ID, role and date."""
    by_id = {row.booking_id: row for row in rows or []}
    out = []
    for entry in bookings:
        tickets = entry.get("ticket_numbers") or []
        base = {"booking_id": entry["booking_id"], "created_at": entry["created_at"], "role": entry["role"]}
        row = by_id.get(entry["booking_id"])
        out.append(SavedPersonBooking(**base, **bookings_service.person_booking(row, viewer.visibility, list(tickets))) if row
                   else SavedPersonBooking(**base))
    return out


def detail(person: store.Person, bookings: list[dict], viewer: BackOfficeUser, rows: list[BookingRow] | None = None) -> SavedPersonDetail:
    base = summary(person).model_dump(exclude={"match"})
    return SavedPersonDetail(
        **base, merged_into_id=person.merged_into_id, bookings=history(bookings, rows, viewer),
        can_manage=viewer.can(MANAGE_PEOPLE), can_merge=viewer.can(MERGE_PEOPLE),
    )


def error(exc: store.PeopleError) -> JSONResponse:
    body = {"detail": exc.message, "code": exc.code}
    for key, value in exc.extra.items():
        body["possible_duplicate" if key == "duplicate" else key] = summary(value).model_dump(mode="json") if isinstance(value, store.Person) else value
    return JSONResponse(body, status_code=exc.status)


def refuse(status: int, code: str, message: str) -> JSONResponse:
    return JSONResponse({"detail": message, "code": code}, status_code=status)


def _document(body: DocumentInput) -> store.DocumentInput:
    return store.DocumentInput(body.id_type, body.document_country, body.document_number, body.document_expiry, body.document_issue_date)


async def _detail(viewer: BackOfficeUser, person_id: str) -> SavedPersonDetail:
    person, bookings = await run_in_threadpool(store.get, owner_of(viewer), person_id)
    rows = None
    if bookings:
        try:
            rows = await run_in_threadpool(_bookings_for, viewer)
        except HTTPException:
            logger.warning("Bookings read failed for a saved person's history")
    return detail(person, bookings, viewer, rows)


FLAGS_BACK_OFFICE_ONLY = "Flags and notes are for Travelian's team only."


def _now() -> datetime:
    return datetime.now(ZoneInfo(settings.dashboard_timezone))


def _expiry_limit(today: date) -> date:
    """Today plus six months: the same "expiring" window as each document's document_validity."""
    year, month = today.year + (today.month + 5) // 12, (today.month + 5) % 12 + 1
    return date(year, month, min(today.day, monthrange(year, month)[1]))


@router.get("", response_model=SavedPersonSearch, response_model_exclude_none=True,
            responses={422: {"description": "Search needs at least 3 characters."},
                       503: {"description": "The flag filter before flags are available."}})
async def search_people(viewer: Viewer,
                        q: Annotated[str | None, Query(min_length=3, max_length=64, description="Full document number, phone, email, or name prefix. Leave out to list the most recent people.")] = None,
                        limit: Annotated[int, Query(ge=1, le=50)] = 20,
                        last_booking: Annotated[Period, Query(description="Last booking made in this period.")] = "all",
                        document_validity: Literal["valid", "expiring", "expired"] | None = None,
                        flag: Literal["normal", "restricted"] | None = None,
                        nationality: Annotated[str | None, Query(pattern=r"^[A-Z]{3}$")] = None,
                        document_expiry_from: date | None = None,
                        document_expiry_to: date | None = None,
                        customer_id: Annotated[str | None, Query(min_length=8, max_length=36, description="Travelers on this customer's bookings.")] = None):
    """With q: exact full document number first, then phone or email, then name prefix. Without q:
    the most recent people (latest booking first, then the most recently saved). Filters narrow either list."""
    if flag and agency_id_of(viewer):
        return refuse(403, "not_allowed", FLAGS_BACK_OFFICE_ONLY)
    now = _now()
    filters = store.PeopleFilters(
        today=now.date(), expiry_limit=_expiry_limit(now.date()), last_booking=period_range(last_booking, now),
        document_validity=document_validity, flag=flag, nationality=nationality, document_expiry_from=document_expiry_from,
        document_expiry_to=document_expiry_to, customer_id=customer_id,
    )
    try:
        people = await run_in_threadpool(store.search, owner_of(viewer), q, limit, filters) if q is not None \
            else await run_in_threadpool(store.recent, owner_of(viewer), limit, filters)
    except store.PeopleError as exc:
        return error(exc)
    return SavedPersonSearch(results=[summary(person) for person in people], can_manage=viewer.can(MANAGE_PEOPLE), can_merge=viewer.can(MERGE_PEOPLE))


@router.get("/counts", response_model=SavedPeopleCounts, response_model_exclude_none=True)
async def people_counts(viewer: Viewer, period: Annotated[Period, Query(description="The period for new people.")] = "all"):
    """The Customers and Travelers summary cards, over the caller's own saved people."""
    now = _now()
    return SavedPeopleCounts(**await run_in_threadpool(store.counts, owner_of(viewer), now.date(), _expiry_limit(now.date()),
                                                       period_range(period, now)))


TypeaheadQuery = Annotated[str, Query(min_length=2, max_length=64, description="At least 2 characters.")]


@router.get("/search", response_model=SavedPersonSearch, response_model_exclude_none=True,
            responses={422: {"description": "Search needs at least 2 characters."}})
async def search_customers(viewer: Viewer, q: TypeaheadQuery):
    """Live search for "Find saved customer" (hold form): up to 8 people by name (partial: given name, surname or full
    name), phone or email (contains), or document number (prefix)."""
    people = await run_in_threadpool(store.typeahead, owner_of(viewer), q, "customer", 8)
    return SavedPersonSearch(results=[summary(person) for person in people], can_manage=viewer.can(MANAGE_PEOPLE), can_merge=viewer.can(MERGE_PEOPLE))


travelers_router = APIRouter(prefix="/admin/travelers", tags=["saved people"], responses={403: {"description": "Not back office."}})


@travelers_router.get("/search", response_model=SavedPersonSearch, response_model_exclude_none=True,
                      responses={422: {"description": "Search needs at least 2 characters."}})
async def search_travelers(viewer: Viewer, q: TypeaheadQuery):
    """Live search for "Use saved traveler" (hold form): up to 8 people by name (partial: given name, surname or full
    name) or document number (prefix)."""
    people = await run_in_threadpool(store.typeahead, owner_of(viewer), q, "traveler", 8)
    return SavedPersonSearch(results=[summary(person) for person in people], can_manage=viewer.can(MANAGE_PEOPLE), can_merge=viewer.can(MERGE_PEOPLE))


@router.get("/{person_id}", response_model=SavedPersonDetail, response_model_exclude_none=True)
async def get_person(viewer: Viewer, person_id: PersonId):
    try:
        return await _detail(viewer, person_id)
    except store.PeopleError as exc:
        return error(exc)


@router.post("", response_model=SavedPersonCreated, response_model_exclude_none=True, status_code=201,
             responses={409: {"description": "possible_duplicate (choose with duplicate_choice) or document_belongs_to_another_person."}})
async def create_person(viewer: Viewer, body: SavedPersonCreate, response: Response):
    if not viewer.can(MANAGE_PEOPLE):
        return refuse(403, "not_allowed", "Saving people requires the manage people permission.")
    values = body.model_dump(exclude={"document", "documents", "duplicate_choice"})
    if body.phone and body.phone_code == "92" and (len(body.phone) != 10 or body.phone.startswith("0")):  # travelian#424
        return refuse(422, "invalid_phone", MOBILE_MESSAGE)
    choice = body.duplicate_choice
    documents = [_document(d) for d in body.documents] if body.documents else ([_document(body.document)] if body.document else [])
    try:
        person, outcome = await run_in_threadpool(store.create, owner_of(viewer), viewer.user_id, values,
                                                  documents[0] if documents else None,
                                                  choice.choice if choice else None, choice.person_id if choice else None, tuple(documents[1:]))
        if outcome != "created":
            response.status_code = 200
        return SavedPersonCreated(person=await _detail(viewer, person.id), outcome=outcome)
    except store.PeopleError as exc:
        return error(exc)


@router.patch("/{person_id}", response_model=SavedPersonDetail, response_model_exclude_none=True)
async def edit_person(viewer: Viewer, person_id: PersonId, body: SavedPersonUpdate):
    """Edit a saved person. Past bookings keep their own copy and never change."""
    if not viewer.can(MANAGE_PEOPLE):
        return refuse(403, "not_allowed", "Editing people requires the manage people permission.")
    try:
        await run_in_threadpool(store.update, owner_of(viewer), viewer.user_id, person_id, body.model_dump(exclude_unset=True))
        return await _detail(viewer, person_id)
    except store.PeopleError as exc:
        return error(exc)


@router.post("/{person_id}/documents", response_model=SavedPersonDetail, response_model_exclude_none=True, status_code=201)
async def add_document(viewer: Viewer, person_id: PersonId, body: DocumentInput):
    if not viewer.can(MANAGE_PEOPLE):
        return refuse(403, "not_allowed", "Changing documents requires the manage people permission.")
    try:
        await run_in_threadpool(store.add_document, owner_of(viewer), viewer.user_id, person_id, _document(body))
        return await _detail(viewer, person_id)
    except store.PeopleError as exc:
        return error(exc)


@router.put("/{person_id}/documents/{document_id}", response_model=SavedPersonDetail, response_model_exclude_none=True)
async def edit_document(viewer: Viewer, person_id: PersonId, document_id: Annotated[str, Path(min_length=8, max_length=36)], body: DocumentInput):
    """Edit a saved document (issue #12): number, country of issue, issue date, expiry. A new number (a renewed passport) keeps the
    old document for past bookings and saves the new one; the same number only updates the dates. Past bookings keep
    their own copy."""
    if not viewer.can(MANAGE_PEOPLE):
        return refuse(403, "not_allowed", "Changing documents requires the manage people permission.")
    try:
        await run_in_threadpool(store.edit_document, owner_of(viewer), viewer.user_id, person_id, document_id, _document(body))
        return await _detail(viewer, person_id)
    except store.PeopleError as exc:
        return error(exc)


@router.delete("/{person_id}/documents/{document_id}", response_model=SavedPersonDetail, response_model_exclude_none=True)
async def remove_document(viewer: Viewer, person_id: PersonId, document_id: Annotated[str, Path(min_length=8, max_length=36)]):
    """Remove a document from the person (kept for past booking links, no longer used or matched)."""
    if not viewer.can(MANAGE_PEOPLE):
        return refuse(403, "not_allowed", "Changing documents requires the manage people permission.")
    try:
        await run_in_threadpool(store.remove_document, owner_of(viewer), viewer.user_id, person_id, document_id)
        return await _detail(viewer, person_id)
    except store.PeopleError as exc:
        return error(exc)


@router.post("/{person_id}/merge", response_model=SavedPersonDetail, response_model_exclude_none=True)
async def merge_person(viewer: Viewer, person_id: PersonId, body: MergeRequest):
    """Merge this person into another: documents and booking links move; this record is marked merged. Logged."""
    if not viewer.can(MERGE_PEOPLE):
        return refuse(403, "not_allowed", "Merging people requires the merge people permission.")
    try:
        await run_in_threadpool(store.merge, owner_of(viewer), viewer.user_id, person_id, body.merge_into_person_id, body.reason.strip())
        return await _detail(viewer, body.merge_into_person_id)
    except store.PeopleError as exc:
        return error(exc)


@router.put("/{person_id}/flag", response_model=SavedPersonDetail, response_model_exclude_none=True)
async def flag_person(viewer: Viewer, person_id: PersonId, body: FlagInput):
    """Flag a person as restricted, with a reason. Flagging again replaces the reason. Logged."""
    if agency_id_of(viewer):
        return refuse(403, "not_allowed", FLAGS_BACK_OFFICE_ONLY)
    if not viewer.can(MANAGE_PEOPLE):
        return refuse(403, "not_allowed", "Flagging people requires the manage people permission.")
    try:
        await run_in_threadpool(store.set_flag, owner_of(viewer), viewer.user_id, person_id, body.reason)
        return await _detail(viewer, person_id)
    except store.PeopleError as exc:
        return error(exc)


@router.delete("/{person_id}/flag", response_model=SavedPersonDetail, response_model_exclude_none=True)
async def unflag_person(viewer: Viewer, person_id: PersonId):
    """Return a person to normal. The cleared flag is kept in the database. Logged."""
    if agency_id_of(viewer):
        return refuse(403, "not_allowed", FLAGS_BACK_OFFICE_ONLY)
    if not viewer.can(MANAGE_PEOPLE):
        return refuse(403, "not_allowed", "Flagging people requires the manage people permission.")
    try:
        await run_in_threadpool(store.clear_flag, owner_of(viewer), viewer.user_id, person_id)
        return await _detail(viewer, person_id)
    except store.PeopleError as exc:
        return error(exc)


@router.get("/{person_id}/notes", response_model=list[SavedPersonNote])
async def person_notes(viewer: Viewer, person_id: PersonId):
    """Notes on a saved person, newest first. Back office only."""
    if agency_id_of(viewer):
        return refuse(403, "not_allowed", FLAGS_BACK_OFFICE_ONLY)
    try:
        rows = await run_in_threadpool(store.notes, owner_of(viewer), person_id)
    except store.PeopleError as exc:
        return error(exc)
    return [SavedPersonNote(**row) for row in rows]


@router.post("/{person_id}/notes", response_model=list[SavedPersonNote], status_code=201)
async def add_person_note(viewer: Viewer, person_id: PersonId, body: NoteInput):
    if agency_id_of(viewer):
        return refuse(403, "not_allowed", FLAGS_BACK_OFFICE_ONLY)
    if not viewer.can(MANAGE_PEOPLE):
        return refuse(403, "not_allowed", "Adding notes requires the manage people permission.")
    try:
        await run_in_threadpool(store.add_note, owner_of(viewer), viewer.user_id, person_id, body.note)
    except store.PeopleError as exc:
        return error(exc)
    return await person_notes(viewer, person_id)


@router.get("/{person_id}/events", response_model=list[SavedPersonEvent])
async def person_events(viewer: Viewer, person_id: PersonId):
    """Audit trail for a saved person (ids and field names only)."""
    try:
        rows = await run_in_threadpool(store.events, owner_of(viewer), person_id)
    except store.PeopleError as exc:
        return error(exc)
    return [SavedPersonEvent(action=r["action"], actor_user_id=r["actor_user_id"], at=r["created_at"], details=r["details"]) for r in rows]


# ---------- a hold's possible duplicate, resolved from the booking's own copy ----------

booking_router = APIRouter(
    prefix="/admin/bookings",
    tags=["saved people"],
    responses={403: {"description": "Not back office, or missing manage_people."},
               404: {"description": "No such booking (or not in the caller's scope), or no such customer or traveler."}},
)


def _validate_booking_copy(values: dict, document: store.DocumentInput | None) -> None:
    """The same checks as POST /customers, applied to the values read from the booking."""
    try:
        SavedPersonCreate.model_validate({**{k: v for k, v in values.items() if v not in (None, "")},
                                          "document": document.__dict__ if document else None})
    except ValidationError:
        raise store.PeopleError(422, "booking_values_invalid", "This booking's saved details don't pass the checks for a saved person.") from None


@booking_router.post(
    "/{booking_id}/saved-people/{role}/{position}/resolve", response_model=SavedPersonCreated, response_model_exclude_none=True,
    responses={409: {"description": "already_linked, document_belongs_to_another_person or person_merged."},
               422: {"description": "person_required (add_to_existing without person_id) or booking_values_invalid."}},
)
async def resolve_booking_person(viewer: BackOfficeOnly, body: DuplicateChoice, role: BookingPersonRole,
                                 booking_id: Annotated[str, Path(max_length=64)], position: Annotated[int, Path(ge=0, le=8)],
                                 response: Response):
    """Resolve a hold's needs_choice. The values come from the booking's own customer or traveler row (the
    customer is position 0); the browser sends only the choice. Links the booking row and is logged."""
    if not viewer.can(MANAGE_PEOPLE):
        return refuse(403, "not_allowed", "Saving people requires the manage people permission.")
    try:
        person, outcome = await run_in_threadpool(store.resolve_from_booking, owner_of(viewer), viewer.user_id, booking_id, role, position,
                                                  body.choice, body.person_id, _validate_booking_copy)
        if outcome == "created":
            response.status_code = 201
        return SavedPersonCreated(person=await _detail(viewer, person.id), outcome=outcome)
    except store.PeopleError as exc:
        return error(exc)
