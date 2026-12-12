from datetime import date, datetime
from decimal import Decimal
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

#: Multi-city: flights in one trip (the website allows the same number).
MAX_LEGS = 4


class SearchLeg(BaseModel):
    """One flight of a multi-city trip."""
    origin: str = Field(min_length=3, max_length=3, examples=["LHE"])
    destination: str = Field(min_length=3, max_length=3, examples=["KHI"])
    departure_date: date

    @field_validator("origin", "destination", mode="before")
    @classmethod
    def uppercase(cls, value: str) -> str:
        return value.strip().upper() if isinstance(value, str) else value

    @model_validator(mode="after")
    def different_airports(self) -> "SearchLeg":
        if self.origin == self.destination:
            raise ValueError("each flight's origin and destination must be different")
        return self


class FlightSearchRequest(BaseModel):
    origin: str = Field(min_length=3, max_length=3, examples=["KHI"])
    destination: str = Field(min_length=3, max_length=3, examples=["DXB"])
    departure_date: date
    return_date: date | None = None
    legs: list[SearchLeg] | None = Field(None, min_length=2, max_length=MAX_LEGS, description=(
        "Multi-city: every flight in order (2 to 4), each on or after the one before. origin, destination and "
        "departure_date may then be left out (they are the first flight's); return_date must be left out."))
    adults: int = Field(default=1, ge=1, le=9)
    children: int = Field(default=0, ge=0, le=8)
    infants: int = Field(default=0, ge=0, le=8)
    cabin: Literal["economy", "premium_economy", "business", "first"] = "economy"
    currency: str = Field(default="PKR", min_length=3, max_length=3)

    @model_validator(mode="before")
    @classmethod
    def first_leg_fills_the_trip(cls, data):
        """Multi-city: origin, destination and departure_date are the first flight's."""
        if isinstance(data, dict) and isinstance(data.get("legs"), list) and data["legs"] and isinstance(data["legs"][0], dict):
            first = data["legs"][0]
            data = {**data, "origin": data.get("origin") or first.get("origin"), "destination": data.get("destination") or first.get("destination"),
                    "departure_date": data.get("departure_date") or first.get("departure_date")}
        return data

    @field_validator("origin", "destination", "currency", mode="before")
    @classmethod
    def uppercase_codes(cls, value: str) -> str:
        return value.upper() if isinstance(value, str) else value

    @model_validator(mode="after")
    def multi_city_rules(self) -> "FlightSearchRequest":
        if self.legs:
            if self.return_date is not None:
                raise ValueError("a multi-city search has no return_date")
            first = self.legs[0]
            if (self.origin, self.destination, self.departure_date) != (first.origin, first.destination, first.departure_date):
                raise ValueError("origin, destination and departure_date must be the first flight's")
            for before, after in zip(self.legs, self.legs[1:]):
                if after.departure_date < before.departure_date:
                    raise ValueError("each flight must be on or after the one before")
        return self

    @property
    def multi_city(self) -> bool:
        return bool(self.legs)

    def trip_legs(self) -> list[SearchLeg]:
        """Every flight of the trip in order: one (one-way), two (round trip) or the multi-city flights."""
        if self.legs:
            return list(self.legs)
        legs = [SearchLeg(origin=self.origin, destination=self.destination, departure_date=self.departure_date)]
        if self.return_date:
            legs.append(SearchLeg(origin=self.destination, destination=self.origin, departure_date=self.return_date))
        return legs

    @field_validator("destination")
    @classmethod
    def destination_differs_from_origin(cls, value: str, info) -> str:
        origin = info.data.get("origin")
        if origin == value:
            raise ValueError("origin and destination must be different")
        return value

    @field_validator("return_date")
    @classmethod
    def return_after_departure(cls, value: date | None, info) -> date | None:
        departure = info.data.get("departure_date")
        if value is not None and departure is not None and value < departure:
            raise ValueError("return_date must be on or after departure_date")
        return value


class FlightSegment(BaseModel):
    airline: str
    flight_number: str
    origin: str
    destination: str
    departure_at: datetime
    arrival_at: datetime
    duration_minutes: int = Field(ge=0)
    cabin: str


class FlightOffer(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: str
    vendor: str
    validating_airline: str
    price: Decimal = Field(ge=0)
    currency: str
    seats_available: int | None = Field(default=None, ge=0)
    segments: list[FlightSegment]


class VendorIssue(BaseModel):
    vendor: str
    code: str
    message: str


class VendorResult(BaseModel):
    vendor: str
    status: Literal["success", "failed", "timeout"]
    duration_ms: int = Field(ge=0)
    offer_count: int = Field(default=0, ge=0)
    error_code: str | None = None


class FlightSearchResponse(BaseModel):
    search_id: str
    status: Literal["complete", "partial", "unavailable"]
    offers: list[FlightOffer]
    vendors_queried: list[str]
    vendors_succeeded: list[str]
    vendors_failed: list[VendorIssue]
    vendor_results: list[VendorResult]
