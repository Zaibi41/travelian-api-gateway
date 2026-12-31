"""Saved people (customers and travelers): requests and responses. Back-office reads carry the stored values in
full (document numbers, dates of birth, phones and emails); the document expiry also comes with a validity status."""

import re
from datetime import date, datetime
from typing import Literal

from pydantic import BaseModel, Field, model_validator

from app.schemas.booking_common import BookingMoney, BookingStatuses

_NAME = r"^[A-Za-z][A-Za-z '\-]{0,24}$"
_NAME_OR_BLANK = r"^([A-Za-z][A-Za-z '\-]{0,24})?$"  # issue 333: one name may be empty when the passport has only one
Title = Literal["MR", "MRS", "MISS", "MASTER"]
IdType = Literal["PSPT", "NATI"]


class SavedDocument(BaseModel):
    id: str
    id_type: IdType
    document_country: str
    document_number: str
    document_expiry: date | None = None
    document_issue_date: date | None = Field(None, description="Optional; documents saved before it existed have none.")
    document_validity: Literal["valid", "expiring", "expired"] | None = None


class SavedPersonFlag(BaseModel):
    """A restricted flag. A person without one is normal."""

    reason: str
    flagged_at: datetime
    flagged_by_user_id: str


class SavedPersonSummary(BaseModel):
    id: str
    title: Title | None = None
    first_name: str
    last_name: str
    date_of_birth: date | None = None
    nationality: str | None = None
    passport_single_name: bool = Field(False, description="Passport has only one name: saved as it is in first_name or last_name; the other is empty.")
    father_husband_name: str | None = None
    other_names: str | None = Field(None, description="Other names shown in the passport.")
    name_note: str | None = None
    phone: str | None = Field(None, description="With country code, e.g. +92 3001234567.")
    email: str | None = None
    documents: list[SavedDocument] = []
    last_booking_at: datetime | None = None
    bookings_count: int = Field(0, description="Bookings this person is on, as customer or traveler.")
    flag: SavedPersonFlag | None = Field(None, description="The restricted flag; omitted for a normal person. Back office only.")
    latest_note: str | None = Field(None, description="Back office only.")
    notes_count: int | None = Field(None, description="Back office only; omitted until flags and notes are available.")
    match: Literal["document", "contact", "name"] | None = Field(None, description="Search only: what matched.")


class SavedPersonBooking(BaseModel):
    """One booking of a saved person's history. Cost and profit only with the cost and margin permission."""

    booking_id: str
    created_at: datetime
    role: Literal["customer", "traveler"]
    pnr: str | None = Field(None, description="Airline PNR; a group booking's only with the supplier names permission.")
    product: str | None = Field(None, description="flight or group (also hotel / umrah).")
    route: str | None = Field(None, description='Airports in travel order, e.g. "LHE → DXB → LHE". Omitted when the flights were not recorded.')
    departure_local: str | None = Field(None, description="First flight's local departure, e.g. 2026-11-19T00:25.")
    airline_code: str | None = Field(None, description="First flight's airline (IATA), for the logo (#75).")
    airline_name: str | None = Field(None, description="First flight's airline name (the airline flown, not the supplier).")
    flight_number: str | None = Field(None, description="Flight number(s) in travel order, e.g. 'PA401 / PA402'.")
    statuses: BookingStatuses | None = None
    ticket_numbers: list[str] = []
    selling_price: BookingMoney | None = None
    supplier_cost: BookingMoney | None = Field(None, description="Cost and margin permission only.")
    profit: BookingMoney | None = Field(None, description="Selling price minus supplier cost. Cost and margin permission only.")
    cost_unknown: bool | None = Field(None, description="Cost and margin permission only: the supplier cost was not recorded.")


class SavedPersonDetail(SavedPersonSummary):
    merged_into_id: str | None = None
    bookings: list[SavedPersonBooking] = []
    can_manage: bool = Field(False, description="May create, edit and change documents (manage_people).")
    can_merge: bool = Field(False, description="May merge people (merge_people).")


class SavedPersonSearch(BaseModel):
    results: list[SavedPersonSummary]
    can_manage: bool = Field(False, description="The caller may create, edit and change documents (manage_people).")
    can_merge: bool = Field(False, description="The caller may merge people (merge_people).")


class DocumentInput(BaseModel):
    id_type: IdType
    document_country: str = Field(pattern=r"^[A-Z]{3}$")
    document_number: str = Field(min_length=3, max_length=20, pattern=r"^[A-Za-z0-9 \-]+$")
    document_expiry: date | None = None
    document_issue_date: date | None = Field(None, description="Optional issue date.")

    @model_validator(mode="after")
    def rules(self):
        if self.id_type == "PSPT" and self.document_expiry is None:
            raise ValueError("A passport needs its expiry date.")
        if self.document_issue_date and self.document_issue_date > date.today():
            raise ValueError("The issue date can't be in the future.")
        if self.document_issue_date and self.document_expiry and self.document_issue_date >= self.document_expiry:
            raise ValueError("The issue date must be before the expiry date.")
        if self.id_type == "NATI" and self.document_country == "PAK" and not re.fullmatch(r"\d{13}", re.sub(r"\D", "", self.document_number)):
            raise ValueError("A Pakistani national ID (CNIC or B-form) is 13 digits.")
        return self


BookingPersonRole = Literal["customer", "traveler"]


class DuplicateChoice(BaseModel):
    choice: Literal["add_to_existing", "keep_separate"]
    person_id: str | None = Field(None, min_length=8, max_length=36,
                                  description="The possible duplicate the choice is about (required for add_to_existing).")


_EXTRA_NAMES = {"father_husband_name": 64, "other_names": 128, "name_note": 200}


def _blank_to_none(values: dict) -> dict:
    return {k: ((v.strip() or None) if isinstance(v, str) and k in _EXTRA_NAMES else v) for k, v in values.items()}


class SavedPersonCreate(BaseModel):
    title: Title | None = None
    first_name: str = Field("", pattern=_NAME_OR_BLANK, description="Required unless passport_single_name and the one name is the last name.")
    last_name: str = Field("", pattern=_NAME_OR_BLANK, description="Required unless passport_single_name and the one name is the first name.")
    passport_single_name: bool | None = Field(None, description='"Passport has only one name": that name is required, the other is not.')
    father_husband_name: str | None = Field(None, max_length=64, description="Optional. Never used on a ticket unless the airline's rule allows it.")
    other_names: str | None = Field(None, max_length=128, description="Optional: other names shown in the passport.")
    name_note: str | None = Field(None, max_length=200, description="Optional.")
    date_of_birth: date | None = None
    nationality: str | None = Field(None, pattern=r"^[A-Z]{3}$")
    phone_code: str | None = Field(None, pattern=r"^[1-9]\d{0,3}$")
    phone: str | None = Field(None, pattern=r"^\d{5,10}$")
    email: str | None = Field(None, max_length=50, pattern=r"^[^\s@]+@[^\s@]+\.[^\s@]+$")
    document: DocumentInput | None = None
    documents: list[DocumentInput] | None = Field(None, max_length=2, description=(
        "Issue 316: the ID card and the passport together (one of each type at most), saved in one step. Instead of document."))
    duplicate_choice: DuplicateChoice | None = Field(None, description="Send after a possible_duplicate answer.")

    @model_validator(mode="before")
    @classmethod
    def blank_extras(cls, data):
        return _blank_to_none(data) if isinstance(data, dict) else data

    @model_validator(mode="after")
    def names(self):
        from app.db.saved_people import name_problem

        problem = name_problem(self.first_name, self.last_name, self.passport_single_name)
        if problem:
            raise ValueError(problem)
        return self

    @model_validator(mode="after")
    def one_document_list(self):
        if self.documents and self.document is not None:
            raise ValueError("Send document or documents, not both.")
        if self.documents and len({d.id_type for d in self.documents}) != len(self.documents):
            raise ValueError("One ID card and one passport at most.")
        return self


class SavedPersonUpdate(BaseModel):
    title: Title | None = None
    first_name: str | None = Field(None, pattern=_NAME_OR_BLANK)
    last_name: str | None = Field(None, pattern=_NAME_OR_BLANK)
    passport_single_name: bool | None = None
    father_husband_name: str | None = Field(None, max_length=64)
    other_names: str | None = Field(None, max_length=128)
    name_note: str | None = Field(None, max_length=200)
    date_of_birth: date | None = None
    nationality: str | None = Field(None, pattern=r"^[A-Z]{3}$")
    phone_code: str | None = Field(None, pattern=r"^[1-9]\d{0,3}$")
    phone: str | None = Field(None, pattern=r"^\d{5,10}$")
    email: str | None = Field(None, max_length=50, pattern=r"^[^\s@]+@[^\s@]+\.[^\s@]+$")

    @model_validator(mode="before")
    @classmethod
    def blank_extras(cls, data):
        return _blank_to_none(data) if isinstance(data, dict) else data


class SavedPersonCreated(BaseModel):
    person: SavedPersonDetail
    outcome: Literal["created", "existing", "added_to_existing"]


class MergeRequest(BaseModel):
    merge_into_person_id: str = Field(min_length=8, max_length=36)
    reason: str = Field(min_length=5, max_length=500)


class SavedPersonEvent(BaseModel):
    action: str
    actor_user_id: str | None = None
    at: datetime
    details: dict = Field(description="Ids and field names only.")


class SaveOutcomeView(BaseModel):
    """What a hold did with saved people. Saving never fails the hold."""

    role: Literal["customer", "traveler"]
    position: int | None = Field(None, description="Traveler position in the request.")
    status: Literal["saved", "linked", "updated", "needs_choice", "conflict", "not_saved", "skipped"]
    person_id: str | None = None
    document_id: str | None = None
    possible_duplicate: SavedPersonSummary | None = Field(None, description="needs_choice: the saved person this may be.")
    reason: str | None = None
    code: str | None = None


class SavedPeopleCounts(BaseModel):
    """Summary cards over the caller's own saved people (merged records excluded)."""

    total: int
    new: int = Field(description="Saved in the period; with period=all, the same as total.")
    possible_duplicates: int = Field(description="Profiles with the same name as another and the same date of birth (or, where one "
                                                 "date of birth is missing, the same email or phone), not kept separate by staff.")
    documents_expiring: int = Field(description="People with an ID card or passport expiring within 6 months (not yet expired).")
    missing_details: int = Field(description="People missing a name, date of birth or nationality.")
    flagged: int | None = Field(None, description="Restricted people. Back office only; omitted until flags are available.")


class FlagInput(BaseModel):
    reason: str = Field(min_length=5, max_length=500)

    @model_validator(mode="before")
    @classmethod
    def trimmed(cls, data):
        return {k: v.strip() if isinstance(v, str) else v for k, v in data.items()} if isinstance(data, dict) else data


class NoteInput(BaseModel):
    note: str = Field(min_length=1, max_length=500)

    @model_validator(mode="before")
    @classmethod
    def trimmed(cls, data):
        return {k: v.strip() if isinstance(v, str) else v for k, v in data.items()} if isinstance(data, dict) else data


class SavedPersonNote(BaseModel):
    id: str
    note: str
    created_by_user_id: str
    created_at: datetime
