"""PNR to itinerary (travelian#475): what the converter takes and returns. No fares, no passport or ID numbers, no dates
of birth: the parser never reads them out of the text."""

from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator

from app.schemas.quotations import ExtraHotelInput

#: A booking's text is a few thousand characters; this leaves room for long portal pages.
MAX_TEXT = 20_000
#: Rs 1,000,000,000 in paisa.
MAX_AMOUNT = 100_000_000_000

TripType = Literal["one_way", "round_trip", "multi_city"]


class PnrText(BaseModel):
    model_config = ConfigDict(extra="forbid")
    text: str = Field(min_length=1, max_length=MAX_TEXT, description="The pasted booking text. Never stored or logged.")


class PnrInvoiceLine(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    description: str = Field(min_length=1, max_length=160)
    quantity: int = Field(default=1, ge=1, le=999, description="Printed as Qty: the amount is quantity x amount_minor.")
    amount_minor: int = Field(ge=0, le=MAX_AMOUNT, description="The rate: paisa for one, as typed by the agent.")


class PnrInvoice(PnrText):
    """An invoice made from the pasted text. A document only: nothing is recorded in books, wallets or bookings."""
    model_config = ConfigDict(extra="forbid")
    invoice_number: str = Field(pattern=r"^[A-Za-z0-9][A-Za-z0-9/_.-]{0,39}$")
    bill_to_name: str = Field(min_length=1, max_length=120)
    bill_to_details: str | None = Field(default=None, max_length=200, description="Phone, email or address, as typed.")
    lines: list[PnrInvoiceLine] = Field(min_length=1, max_length=20)
    hotels: list[ExtraHotelInput] = Field(default_factory=list, max_length=10, description="Priced hotel stays: rooms x nights x rate per night.")
    discount_minor: int = Field(default=0, ge=0, le=MAX_AMOUNT)
    tax_minor: int = Field(default=0, ge=0, le=MAX_AMOUNT, description="Added after the discount; printed only when entered.")
    amount_due_minor: int | None = Field(default=None, ge=0, le=MAX_AMOUNT,
                                         description="Absent: the items' total less the discount, plus the tax.")

    @property
    def items_total(self) -> int:
        hotels = sum(hotel.rooms * (hotel.check_out - hotel.check_in).days * hotel.rate_minor for hotel in self.hotels)
        return sum(line.quantity * line.amount_minor for line in self.lines) + hotels

    @model_validator(mode="after")
    def amounts_fit(self) -> "PnrInvoice":
        if not self.bill_to_name.strip():
            raise ValueError("Enter who the invoice is billed to.")
        total = self.items_total
        if self.discount_minor > total:
            raise ValueError("The discount is more than the items' total.")
        if self.amount_due_minor is not None and self.amount_due_minor > total - self.discount_minor + self.tax_minor:
            raise ValueError("The amount due is more than the total.")
        return self


class PnrInvoiceNumber(BaseModel):
    invoice_number: str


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


class PnrTimeLimit(BaseModel):
    """The ticketing time limit read from the text (the earliest one)."""
    date: str = Field(description="YYYY-MM-DD, in Pakistan time.")
    time: str | None = Field(default=None, description="HH:MM in Pakistan time. Absent when the text gives no time.")
    stated_zone: str | None = Field(default=None, description="The time zone the text says (another zone is converted to "
                                    "Pakistan time; 'local time' is not). Absent: none is written, Pakistan time is assumed.")


class PnrConversion(BaseModel):
    pnr: str | None = None
    ticketing_limit: PnrTimeLimit | None = None
    trip_type: TripType | None = Field(default=None, description="Absent when no flight was found.")
    route: str = Field(default="", description="For example LHE-DXB-LHR; ' / ' where the trip is not continuous.")
    travel_date: str | None = Field(default=None, description="The first departure date, YYYY-MM-DD.")
    flights: list[PnrFlight]
    passengers: list[PnrPassenger]
    warnings: list[str] = Field(default_factory=list, description="Warnings that belong to no single flight.")
