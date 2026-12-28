"""Ticket quotations (gateway#101): create from a flight search result, share, revise, accept after revalidation.

What each viewer receives is decided in app.services.quotations. A quotation never carries supplier names, supplier cost,
margin or internal ids; the public view carries even less (no agency or user ids, no markup split).
"""

from datetime import date, datetime
from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field, StringConstraints, model_validator

from app.schemas.live_flights import FlightMoney

Status = Literal["draft", "sent", "accepted", "expired"]
StatusFilter = Literal["draft", "sent", "expiring", "expired", "accepted"]
Product = Literal["flight", "group"]


class QuotationCreate(BaseModel):
    search_id: str | None = Field(None, min_length=8, max_length=64, description="The flight search the fares come from (admin Search > Flights).")
    fare_ids: list[str] | None = Field(None, min_length=1, max_length=4, description="Outbound fare, then the return fare for a round trip; one per "
                                       "flight for multi-city: the same ids reprice takes.")
    group_ticket_id: str | None = Field(None, pattern=r"^[0-9a-f-]{36}$", description="A Group Ticketing fare (its id from the group search), "
                                        "instead of search_id and fare_ids. Priced on the server for adults, children and infants.")
    adults: int = Field(1, ge=1, le=9, description="Group fares only: the travelers quoted.")
    children: int = Field(0, ge=0, le=8, description="Group fares only.")
    infants: int = Field(0, ge=0, le=9, description="Group fares only; at most one per adult.")
    customer_name: str | None = Field(None, max_length=120)
    markup_minor: int = Field(0, ge=0, le=100_000_000, description="The sender's own markup on the fare, for the whole quotation, in minor units.")
    valid_until: datetime | None = Field(None, description="Default: 24 hours from now. At most 30 days ahead.")
    markup_percent: float | None = Field(None, ge=0, le=100, description="The markup as a percentage of the fare, instead of markup_minor.")
    expected_total_minor: int | None = Field(None, ge=0, description="The total the sender saw in the preview: refused (409 price_changed) "
                                             "when the quotation would cost something else.")

    @model_validator(mode="after")
    def one_source(self):
        flight = self.search_id is not None or self.fare_ids is not None
        if self.group_ticket_id is not None and flight:
            raise ValueError("send either search_id and fare_ids, or group_ticket_id")
        if self.group_ticket_id is None and (self.search_id is None or not self.fare_ids):
            raise ValueError("send search_id and fare_ids, or group_ticket_id")
        if self.infants > self.adults:
            raise ValueError("at most one infant per adult")
        return self


class QuotationPreview(QuotationCreate):
    """Flight search fares only. Leave markup_minor and markup_percent out to start at the usual markup: the one of the latest
    flight quotation of the caller's scope (an agency's own; back office: Travelian's)."""
    markup_minor: int | None = Field(None, ge=0, le=100_000_000)  # type: ignore[assignment]


class QuotationPreviewView(BaseModel):
    image: str = Field(description="The image the customer would get, as a base64 PNG. Nothing is saved.")
    fare: FlightMoney
    markup: FlightMoney
    markup_percent: float | None = Field(None, description="Set when the markup is a percentage of the fare.")
    total: FlightMoney
    valid_until: datetime = Field(description="Send it back to create the quotation exactly as previewed.")


# ---------- package lines: hotel, visa, transfer and other services; an Umrah package is these same lines ----------

Name = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=120)]
Rate = Annotated[int, Field(ge=0, le=1_000_000_000, description="Selling price in minor units.")]


class HotelLineInput(BaseModel):
    hotel: Name
    city: Name
    check_in: date
    check_out: date
    room_type: Name
    meal_plan: Name
    rooms: int = Field(ge=1, le=99)
    rate_minor: Rate = Field(description="Per room per night, in minor units.")

    @model_validator(mode="after")
    def stay(self):
        if not 1 <= (self.check_out - self.check_in).days <= 90:
            raise ValueError("check-out must be 1 to 90 nights after check-in")
        return self


class VisaLineInput(BaseModel):
    country: Name
    visa_type: Name
    processing_time: Name
    passengers: int = Field(ge=1, le=99)
    fee_minor: Rate = Field(description="Per passenger, in minor units.")


class ServiceLineInput(BaseModel):
    service: Name
    quantity: int = Field(ge=1, le=999)
    rate_minor: Rate


class PackageInput(BaseModel):
    """Everything added to a quotation beside the flights. It replaces what was there; empty removes it. Line amounts, nights and
    totals are worked out by the gateway and are not accepted."""
    model_config = ConfigDict(extra="forbid")

    hotels: list[HotelLineInput] = Field(default_factory=list, max_length=10)
    visas: list[VisaLineInput] = Field(default_factory=list, max_length=10)
    services: list[ServiceLineInput] = Field(default_factory=list, max_length=20)
    discount_minor: int = Field(0, ge=0, le=100_000_000_000)
    received_minor: int = Field(0, ge=0, le=100_000_000_000, description="Amount already received from the customer. It is only shown "
                                "on the quotation: nothing is posted to a ledger or wallet.")


class HotelLine(HotelLineInput):
    nights: int
    amount: FlightMoney


class VisaLine(VisaLineInput):
    amount: FlightMoney


class ServiceLine(ServiceLineInput):
    amount: FlightMoney


class QuotationPackage(BaseModel):
    hotels: list[HotelLine] = []
    visas: list[VisaLine] = []
    services: list[ServiceLine] = []
    flights: FlightMoney = Field(description="The flights' price (fare and markup). Only this is what Accept books.")
    subtotal: FlightMoney = Field(description="flights + every line.")
    discount: FlightMoney
    received: FlightMoney
    balance: FlightMoney = Field(description="total - received.")


class QuotationRevise(BaseModel):
    package: PackageInput | None = Field(None, description="Replace the hotel, visa and service lines, discount and amount received. "
                                         "Left out: kept as they are.")
    customer_name: str | None = Field(None, max_length=120, description="Send null to clear it.")
    markup_minor: int | None = Field(None, ge=0, le=100_000_000)
    valid_until: datetime | None = Field(None, description="At most 30 days ahead.")
    refresh_price: bool = Field(False, description="Take the fare's current price (revalidated with the supplier) instead of the saved one.")


class QuotationAccept(BaseModel):
    accept_price_change: bool = Field(False, description="Needed when the fare costs something different now than in the quotation.")


class QuotationBooking(BaseModel):
    booking_id: str = Field(min_length=3, max_length=64, description="The reference (TRV-...) of the booking made from this quotation.")


class QuotationSummary(BaseModel):
    pending: int = Field(ge=0, description="Quotes drafted but not sent or accepted, and still valid: for the caller's scope.")


class QuoteFlight(BaseModel):
    direction: Literal["outbound", "return"] = "outbound"
    leg: int | None = Field(None, description="Multi-city: which flight (1, 2, ...).")
    origin: str
    destination: str
    airline_code: str | None = None
    airline_name: str | None = None
    flight_number: str | None = None
    departure_local: str | None = Field(None, description="Local time at origin, YYYY-MM-DDTHH:MM.")
    arrival_local: str | None = None
    duration_minutes: int | None = None
    stops: int | None = None
    stop_cities: list[str] = []
    fare_name: str | None = None
    baggage: str | None = None
    meal: str | None = None


class Travelers(BaseModel):
    adults: int
    children: int
    infants: int


class Trip(BaseModel):
    origin: str
    destination: str
    departure_date: date
    return_date: date | None = None
    multi_city: bool = False
    cabin: str


class QuotationView(BaseModel):
    id: str
    product: Product = Field("flight", description="group: made from a Group Ticketing fare.")
    status: Status = Field(description="expired: valid_until has passed and it was not accepted.")
    expiring: bool = Field(description="Not expired, and valid for less than 2 more hours.")
    customer_name: str | None = None
    quoted_by: str = Field(description="The agency's name, or Travelian.")
    trip: Trip
    travelers: Travelers
    flights: list[QuoteFlight]
    fare: FlightMoney = Field(description="The fare as the sender's role is priced for it, when it was quoted.")
    markup: FlightMoney
    total: FlightMoney = Field(description="What the customer sees: fare + markup, plus any package lines, less the discount.")
    package: QuotationPackage | None = Field(None, description="Set only when lines, a discount or an amount received were added.")
    valid_until: datetime
    sent_at: datetime | None = None
    accepted_at: datetime | None = None
    revision: int
    created_at: datetime
    share_token: str = Field(description="The key of the public view and PDF; share only with the customer.")
    can_change: bool = Field(description="The caller may send, revise and accept it: it was made in the caller's own scope "
                                         "(their agency, or Travelian's own for back office).")
    booking_id: str | None = Field(None, description="The booking reference (TRV-...) this quotation became. Set only once a booking made "
                                                      "from it is recorded; that is what makes it Accepted.")


class QuotationList(BaseModel):
    total: int
    items: list[QuotationView]


class QuotationAgencyContact(BaseModel):
    """The contact details the sending agency has filled in on its profile; one it has not filled in is left out."""
    phone: str | None = None
    email: str | None = None
    website: str | None = None


class PublicQuotationView(BaseModel):
    product: Product = "flight"
    logo_url: str | None = Field(None, description="The sending agency's logo (public link), only when the agency has set one. "
                                 "Quotes made by Travelian carry none: the page and PDF use the Travelian logo.")
    quoted_by: str
    agency_contact: QuotationAgencyContact | None = Field(None, description="Present (possibly empty) only on an agency's quotation: "
                                                          "the page shows these and none of Travelian's details. Absent on Travelian's own.")
    customer_name: str | None = None
    trip: Trip
    travelers: Travelers
    flights: list[QuoteFlight]
    total: FlightMoney
    package: QuotationPackage | None = None
    valid_until: datetime
    expired: bool
    accepted: bool


class QuotationShare(BaseModel):
    whatsapp_text: str = Field(description="Plain text for a WhatsApp message: the quotation lines, no link, ending with the sender's name.")
    whatsapp_url: str = Field(description="https://wa.me/?text=... for the same text: opens WhatsApp to choose who gets it.")
    page_url: str = Field(description="Public link to the quotation page on the website (PUBLIC_SITE_URL + /quotation/<token>; no sign-in).")
    pdf_url: str = Field(description="Public link to the quotation PDF (no sign-in).")
    image_text: str = Field(description="Short WhatsApp text to send with the quotation image.")
    image_whatsapp_url: str = Field(description="https://wa.me/?text=... for image_text (a wa.me link can't attach the image).")


class Revalidation(BaseModel):
    search_id: str = Field(description="A fresh search for the same trip: continue with reprice and the hold using these.")
    fare_ids: list[str] = Field(description="The same flights and fare, found in the fresh search, in the order reprice takes.")
    expires_at: datetime
    quoted_fare: FlightMoney
    current_fare: FlightMoney
    price_changed: bool
    current_total: FlightMoney = Field(description="current_fare + the quotation's markup.")


class QuotationAccepted(BaseModel):
    """The fare was revalidated; nothing is accepted yet. The quotation becomes Accepted when the booking made from it is recorded
    (POST /quotations/{id}/booking)."""
    quotation: QuotationView
    revalidation: Revalidation
