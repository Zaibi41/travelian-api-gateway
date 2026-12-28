"""The customer board (travelian#474): enquiries followed up by stage and date."""

from datetime import date, datetime
from typing import Annotated, Literal

from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, StringConstraints, field_validator

from app.schemas.live_flights import FlightMoney

Stage = Literal["enquiry", "quoted", "accepted", "won", "lost"]
Name = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=120)]
Phone = Annotated[str, StringConstraints(strip_whitespace=True, max_length=20, pattern=r"^(\+?[0-9 ()-]{7,20})?$")]
Email = Annotated[str, StringConstraints(strip_whitespace=True, max_length=254, pattern=r"^([^@\s]+@[^@\s]+\.[^@\s]+)?$")]
Note = Annotated[str, StringConstraints(strip_whitespace=True, max_length=500)]
Link = Annotated[str, StringConstraints(max_length=36)]
Pnr = Annotated[str, StringConstraints(strip_whitespace=True, to_upper=True, max_length=7, pattern=r"^([A-Za-z0-9]{5,7})?$")]
RemindHours = Literal[1, 3, 6, 24, 48]


class _Card(BaseModel):
    model_config = ConfigDict(extra="forbid")

    @field_validator("phone", "email", "note", "person_id", "quotation_id", "pnr", check_fields=False)
    @classmethod
    def blank_is_none(cls, value: str | None) -> str | None:
        return value or None


class BoardCardCreate(_Card):
    customer_name: Name
    phone: Phone | None = None
    email: Email | None = None
    person_id: Link | None = None
    quotation_id: Link | None = None
    stage: Stage = "enquiry"
    follow_up_on: date | None = None
    note: Note | None = None
    pnr: Pnr | None = None
    ticket_by: AwareDatetime | None = Field(default=None, description="The ticketing time limit, with its UTC offset.")
    ticket_remind_hours: RemindHours | None = Field(default=None, description="Hours before the limit; 24 when not sent.")


class BoardCardUpdate(_Card):
    """Only the fields sent are changed; an empty value clears an optional one."""

    customer_name: Name | None = None
    phone: Phone | None = None
    email: Email | None = None
    person_id: Link | None = None
    quotation_id: Link | None = None
    stage: Stage | None = None
    follow_up_on: date | None = None
    note: Note | None = None
    pnr: Pnr | None = None
    ticket_by: AwareDatetime | None = None
    ticket_remind_hours: RemindHours | None = None


class BoardQuotation(BaseModel):
    id: str
    origin: str
    destination: str
    total: FlightMoney
    status: str


class BoardCard(BaseModel):
    id: str
    customer_name: str
    phone: str | None = None
    email: str | None = None
    person_id: str | None = None
    quotation: BoardQuotation | None = None
    stage: Stage
    follow_up_on: date | None = None
    note: str | None = None
    pnr: str | None = None
    ticket_by: datetime | None = Field(default=None, description="The ticketing time limit.")
    ticket_remind_hours: int | None = Field(default=None, description="Hours before the limit the email is sent.")
    updated_at: datetime


class Board(BaseModel):
    cards: list[BoardCard]
    #: Today in Pakistan: a follow-up on or before it is due.
    today: date
