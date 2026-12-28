"""Customer page links (PNR gap). PublicTrip is an allowlist: what a customer's page may hold is only what is named here."""

from datetime import date, datetime
from typing import Literal

from pydantic import BaseModel, Field


class CustomerLinkState(BaseModel):
    active: bool = Field(description="A link to this booking's customer page is on.")
    expires_at: datetime | None = None
    created_at: datetime | None = None


class CustomerLinkCreated(BaseModel):
    url: str = Field(description="The page's address. Shown only now: only a hash of its token is kept.")
    expires_at: datetime


class TripRequest(BaseModel):
    token: str = Field(description="From the part of the page address after '#'.")


class TripDocumentRequest(TripRequest):
    format: Literal["pdf", "png"] = "pdf"


class TripBrand(BaseModel):
    agency: bool = Field(description="false: Travelian's own booking.")
    name: str
    phone: str | None = None
    email: str | None = None
    website: str | None = None
    logo: str | None = Field(None, description="The agency's logo as a data: URL.")


class TripFlight(BaseModel):
    direction: Literal["outbound", "return"] | None = None
    leg: int | None = Field(None, description="Multi-city: the flight's number in the trip.")
    airline_code: str | None = None
    airline_name: str | None = None
    flight_number: str | None = None
    origin: str
    origin_city: str | None = None
    destination: str
    destination_city: str | None = None
    departure_local: str | None = None
    arrival_local: str | None = None
    departure_terminal: str | None = None
    arrival_terminal: str | None = None
    duration: str | None = None
    stops: str | None = None
    cabin: str | None = None
    baggage: str
    meal: str


class TripHotel(BaseModel):
    name: str
    address: str | None = None
    city: str | None = None
    check_in: date
    check_out: date
    nights: int
    room: str | None = None
    board: str | None = None
    rooms: int


class TripPassenger(BaseModel):
    name: str
    type: Literal["Adult", "Child", "Infant"]
    ticket_number: str | None = None


class PublicTrip(BaseModel):
    brand: TripBrand
    reference: str
    pnr: str | None = None
    status: str
    flights: list[TripFlight] = []
    hotel: TripHotel | None = None
    passengers: list[TripPassenger] = []
    document: Literal["itinerary", "eticket"] | None = Field(None, description="What can be downloaded, if anything.")
