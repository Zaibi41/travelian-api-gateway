"""PNR to itinerary (travelian#475): what the converter takes and returns. No fares, no passport or ID numbers, no dates
of birth: the parser never reads them out of the text."""

from typing import Literal

from pydantic import BaseModel, ConfigDict, Field

#: A booking's text is a few thousand characters; this leaves room for long portal pages.
MAX_TEXT = 20_000

TripType = Literal["one_way", "round_trip", "multi_city"]


class PnrText(BaseModel):
    model_config = ConfigDict(extra="forbid")
    text: str = Field(min_length=1, max_length=MAX_TEXT, description="The pasted booking text. Never stored or logged.")


class PnrAirport(BaseModel):
    code: str
    city: str | None = Field(default=None, description="Absent when the airport code is unknown.")
    airport: str | None = None


class PnrLayover(BaseModel):
    airport: str = Field(description="Where the passenger arrives before this flight.")
    minutes: int
    changes_airport: bool = Field(default=False, description="This flight leaves from another airport of the same city.")


class PnrFlight(BaseModel):
    airline_code: str
    airline_name: str | None = Field(default=None, description="Absent when the airline code is unknown.")
    flight_number: str = Field(description="Without the airline code.")
    origin: PnrAirport
    destination: PnrAirport
    departure_local: str = Field(description="YYYY-MM-DDTHH:MM, local time at the origin.")
    arrival_local: str | None = Field(default=None, description="YYYY-MM-DDTHH:MM, local time at the destination.")
    duration_minutes: int | None = None
    day_offset: int = Field(default=0, description="Arrival date minus departure date, in days.")
    journey: int = Field(description="1 for the first journey of the trip, then 2, 3, ...")
    layover: PnrLayover | None = None
    warnings: list[str] = Field(default_factory=list)


class PnrPassenger(BaseModel):
    title: str | None = None
    name: str
    type: Literal["adult", "child", "infant"]


class PnrConversion(BaseModel):
    pnr: str | None = None
    trip_type: TripType | None = Field(default=None, description="Absent when no flight was found.")
    route: str = Field(default="", description="For example LHE-DXB-LHR; ' / ' where the trip is not continuous.")
    travel_date: str | None = Field(default=None, description="The first departure date, YYYY-MM-DD.")
    flights: list[PnrFlight]
    passengers: list[PnrPassenger]
    warnings: list[str] = Field(default_factory=list, description="Warnings that belong to no single flight.")
