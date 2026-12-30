"""Flight Operations lists (back office)."""

from datetime import datetime
from typing import Literal

from pydantic import BaseModel, Field


class GroupDeparture(BaseModel):
    booking_id: str
    departure_at: datetime = Field(description="First flight's departure (local time at the origin, Pakistan time zone assumed).")
    route: str | None = Field(None, description='e.g. "LHE → JED → LHE".')
    airline_name: str | None = None
    flight_number: str | None = None
    customer_or_agency: str | None = None


class GroupDeparturesWithoutFinalPnr(BaseModel):
    window_hours: int
    total: int
    items: list[GroupDeparture] = Field(description="Soonest departure first.")


class GroupAwaitingFinalPnrItem(BaseModel):
    booking_id: str = Field(description='The booking reference, or "TSE-<number>" for a Ticket Sale Entry.')
    kind: Literal["booking", "ticket_sale"] = "booking"
    ticket_sale_number: int | None = Field(None, description="kind ticket_sale: the entry number (opens it on Ticket Sale Entry).")
    departure_at: datetime | None = Field(None, description="First flight's departure (Pakistan time zone assumed); none when no flight is recorded.")
    departs_soon: bool = Field(description="Leaves within window_hours: the final PNR is due now.")
    route: str | None = Field(None, description='e.g. "LHE → JED → LHE".')
    airline_name: str | None = None
    flight_number: str | None = None
    customer_or_agency: str | None = None
    return_departure_at: datetime | None = Field(None, description="travelian#565: a return ticket's way back.")
    return_flight_number: str | None = None
    supplier_name: str | None = Field(None, description="Only for viewers who may see supplier names.")


class GroupAwaitingFinalPnr(BaseModel):
    """The Dashboard tracker (travelian#13): every paid group booking (and group Ticket Sale Entry) still waiting for the final PNR."""

    window_hours: int = Field(description="A booking leaving within this many hours is marked departs_soon.")
    total: int
    departs_soon: int = Field(description="How many of them leave within window_hours.")
    items: list[GroupAwaitingFinalPnrItem] = Field(description="Soonest departure first; bookings with no flight recorded last.")
