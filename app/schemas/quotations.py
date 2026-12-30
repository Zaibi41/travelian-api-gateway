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
Product = Literal["flight", "group", "umrah"]
Source = Literal["search", "group", "manual"]
PriceKind = Literal["adult", "child", "infant", "sharing", "quad", "triple", "double"]
ROOM_KINDS = ("sharing", "quad", "triple", "double")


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
    customer_phone: str | None = Field(None, max_length=30, description="Flight search fares: the customer's contact number, printed "
                                       "beside the name.")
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
    html: str = Field(description="The document the customer would get (the same page as its PDF and image). Nothing is saved.")
    fare: FlightMoney
    markup: FlightMoney
    markup_percent: float | None = Field(None, description="Set when the markup is a percentage of the fare.")
    total: FlightMoney
    valid_until: datetime = Field(description="Send it back to create the quotation exactly as previewed.")


# ---------- manual quotations: an Umrah package or a flight typed in by hand ----------

#: Far beyond any trip, and leaves room for "the next day" (date arithmetic has an end).
TravelDate = Annotated[date, Field(ge=date(2000, 1, 1), le=date(2100, 12, 31))]
#: Upper-cased while validating: the pattern keeps it ASCII, so it can't grow past its length afterwards.
FlightNumber = Annotated[str, StringConstraints(strip_whitespace=True, to_upper=True, max_length=10, pattern=r"^[A-Za-z0-9 -]{1,10}$")]
Money = Annotated[int, Field(ge=0, le=1_000_000_000)]


def _text(longest: int):
    return Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=longest)]


Airport = Annotated[str, StringConstraints(strip_whitespace=True, to_upper=True, pattern=r"^[A-Za-z]{3}$")]
Clock = Annotated[str, StringConstraints(pattern=r"^([01]\d|2[0-3]):[0-5]\d$")]


class _Typed(BaseModel):
    model_config = ConfigDict(extra="forbid")


class ManualPriceInput(_Typed):
    kind: PriceKind = Field(description="Flight: adult, child, infant. Umrah: sharing, quad, triple, double (per adult), child, infant.")
    count: int = Field(ge=0, le=99, description="Travelers at this rate. Umrah: 0 prints the rate without adding it to the total.")
    cost_minor: int = Field(ge=0, le=1_000_000_000, description="The sender's cost per person in paisa. Never shown to the customer.")


class ManualFlightInput(_Typed):
    direction: Literal["outbound", "return"] = "outbound"
    origin: Airport
    destination: Airport
    airline: _text(60)
    flight_number: FlightNumber
    date: TravelDate
    departure_time: Clock
    arrival_time: Clock = Field(description="Earlier than the departure time means it lands the next day.")
    stops: int = Field(0, ge=0, le=3)
    via: list[_text(40)] = Field(default_factory=list, max_length=3, description="The cities of the stops.")
    baggage: _text(40) | None = None
    meal: _text(40) | None = None
    fare_name: _text(40) | None = None
    status: _text(20) | None = Field(None, description="Printed under the class, as typed (e.g. Confirmed).")


class ManualHotelInput(_Typed):
    name: _text(80)
    check_in: TravelDate | None = Field(None, description="With check_out, or neither: nights are worked out from the two.")
    check_out: TravelDate | None = None
    distance_m: int | None = Field(None, ge=0, le=100_000, description="Metres to the Haram (Makkah) or to Masjid an-Nabawi (Madinah).")
    meals: _text(60) | None = None

    @model_validator(mode="after")
    def stay(self):
        if (self.check_in is None) != (self.check_out is None):
            raise ValueError("give both check-in and check-out, or neither")
        if self.check_in and self.check_out and not 1 <= (self.check_out - self.check_in).days <= 90:
            raise ValueError("check-out must be 1 to 90 nights after check-in")
        return self


class ExtraVisaInput(_Typed):
    kind: Literal["visa"]
    country: _text(60)
    visa_type: _text(60)
    entries: _text(30) = Field(description='e.g. "Single entry".')
    processing_time: _text(60)
    passengers: int = Field(ge=1, le=99)
    fee_minor: Money = Field(description="The price per passenger, as the customer pays it: no markup is added.")


class ExtraServiceInput(_Typed):
    kind: Literal["service"]
    name: _text(80) = Field(description="Transport or another service.")
    quantity: int = Field(ge=1, le=999)
    rate_minor: Money = Field(description="The price of one, as the customer pays it: no markup is added.")


class ExtraHotelInput(_Typed):
    kind: Literal["hotel"]
    hotel: _text(120) = Field(description="The hotel's name.")
    city: _text(60) | None = None
    check_in: date
    check_out: date
    room_type: _text(60) | None = None
    meal: _text(60) | None = None
    rooms: int = Field(ge=1, le=99)
    rate_minor: Money = Field(description="One room for one night, as the customer pays it: no markup is added.")

    @model_validator(mode="after")
    def stay(self):
        if not 1 <= (self.check_out - self.check_in).days <= 90:
            raise ValueError("check-out must be 1 to 90 nights after check-in")
        return self


ExtraLineInput = Annotated[ExtraVisaInput | ExtraServiceInput | ExtraHotelInput, Field(discriminator="kind")]


class UmrahInclusions(_Typed):
    visa: bool = False
    transport: bool = False
    ziyarat: bool = False
    ticket: bool = False


class UmrahPackage(_Typed):
    name: _text(120) = Field(description='Package name and length, e.g. "15-day Standard".')
    departure_date: TravelDate | None = None
    return_date: TravelDate | None = None
    departure_city: _text(60) | None = None
    makkah: ManualHotelInput
    madinah: ManualHotelInput
    inclusions: UmrahInclusions
    transport_note: _text(120) | None = None

    @model_validator(mode="after")
    def complete(self):
        if self.departure_date and self.return_date and self.return_date < self.departure_date:
            raise ValueError("the return date is before the departure date")
        if not any(self.inclusions.model_dump().values()):
            raise ValueError("tick at least one inclusion")
        return self


class ManualPassenger(_Typed):
    name: _text(80)
    type: Literal["adult", "child", "infant"] = "adult"


class ManualQuotationCreate(_Typed):
    """What is typed. Selling prices, the markup amount and the total are worked out by the gateway."""
    product: Literal["flight", "umrah"]
    trip_type: Literal["oneway", "roundtrip", "multicity"] | None = Field(None, description="Flight quotes only.")
    customer_name: str | None = Field(None, max_length=120)
    flights: list[ManualFlightInput] = Field(default_factory=list, max_length=8, description="Umrah: none means no flight is listed.")
    umrah: UmrahPackage | None = None
    prices: list[ManualPriceInput] = Field(min_length=1, max_length=6)
    markup_minor: int | None = Field(None, ge=0, le=100_000_000, description="For the whole quotation, spread over adults and children.")
    markup_percent: float | None = Field(None, ge=0, le=100, description="Instead of markup_minor: added to each cost.")
    valid_until: datetime | None = Field(None, description="Default: 24 hours from now. At most 30 days ahead.")
    extra_lines: list[ExtraLineInput] = Field(default_factory=list, max_length=20, description="Visa, hotel, transport and other priced lines.")
    discount_minor: int = Field(0, ge=0, le=100_000_000_000, description="Taken off the subtotal; never more than it.")
    tax_minor: int = Field(0, ge=0, le=100_000_000_000, description="Added after the discount; printed only when entered.")
    pnr: Annotated[str, StringConstraints(strip_whitespace=True, to_upper=True, pattern=r"^[A-Za-z0-9]{5,10}$")] | None = Field(None, description="Flight quotes only.")
    passengers: list[ManualPassenger] = Field(default_factory=list, max_length=20, description="Flight quotes only: names to print.")
    customer_phone: _text(30) | None = None
    customer_email: Annotated[str, StringConstraints(strip_whitespace=True, max_length=120, pattern=r"^[^@\s]+@[^@\s]+\.[^@\s]+$")] | None = None
    show_contact: bool = Field(False, description="Print the customer's phone and email on the quotation.")
    show_per_person: bool = Field(False, description="Print the price per person.")
    show_validity: bool = Field(False, description="Print until when the price holds.")
    refund_note: str | None = Field(None, max_length=120, description="Flight quotes only.")
    notes: str | None = Field(None, max_length=300)
    expected_total_minor: int | None = Field(None, ge=0, description="The total seen in the preview: 409 price_changed when it differs.")

    @model_validator(mode="after")
    def consistent(self):
        counts = {line.kind: line.count for line in self.prices}
        if len(counts) != len(self.prices):
            raise ValueError("give each price once")
        infants = counts.get("infant", 0)
        if self.product == "flight":
            if self.umrah is not None or set(counts) - {"adult", "child", "infant"}:
                raise ValueError("a flight quote has adult, child and infant prices and no Umrah package")
            if self.trip_type is None or not self.flights:
                raise ValueError("a flight quote needs a trip type and at least one flight")
            directions = {flight.direction for flight in self.flights}
            if self.trip_type == "roundtrip" and directions != {"outbound", "return"}:
                raise ValueError("a return trip needs outbound and return flights")
            if self.trip_type != "roundtrip" and directions != {"outbound"}:
                raise ValueError("only a return trip has return flights")
            if self.trip_type == "multicity" and len(self.flights) < 2:
                raise ValueError("a multi-city trip needs at least two flights")
            adults = counts.get("adult", 0)
            if not 1 <= adults <= 9 or counts.get("child", 0) > 8:
                raise ValueError("adults 1 to 9 and children 0 to 8")
        else:
            if self.pnr or self.passengers:
                raise ValueError("a PNR and passenger names are for flight quotes")
            if self.umrah is None:
                raise ValueError("an Umrah quote needs the package details")
            if self.trip_type is not None or self.refund_note or "adult" in counts:
                raise ValueError("an Umrah quote is priced per room type, plus child and infant")
            adults = sum(counts.get(kind, 0) for kind in ROOM_KINDS)
            if not adults:
                raise ValueError("price at least one room type for one adult or more")
        if infants > adults:
            raise ValueError("at most one infant per adult")
        if not sum(line.count * line.cost_minor for line in self.prices):
            raise ValueError("the cost must be more than zero")
        return self


class ManualPriceLine(BaseModel):
    kind: PriceKind
    label: str
    count: int
    price: FlightMoney = Field(description="Per person.")


class ManualHotel(BaseModel):
    name: str
    check_in: date | None = None
    check_out: date | None = None
    nights: int | None = None
    distance_m: int | None = None
    meals: str | None = None


class UmrahPackageView(BaseModel):
    name: str
    departure_date: date | None = None
    return_date: date | None = None
    departure_city: str | None = None
    makkah: ManualHotel
    madinah: ManualHotel
    inclusions: UmrahInclusions
    transport_note: str | None = None


class VisaExtraLine(ExtraVisaInput):
    amount: FlightMoney


class ServiceExtraLine(ExtraServiceInput):
    amount: FlightMoney


class HotelExtraLine(ExtraHotelInput):
    nights: int
    amount: FlightMoney


class QuotationReceived(BaseModel):
    """Money the customer has paid so far, as noted by the sender. It is only shown: nothing is posted to a ledger or wallet."""
    model_config = ConfigDict(extra="forbid")
    received_minor: int = Field(ge=0, le=100_000_000_000)
    show_balance: bool = Field(False, description="Print the amount received and the balance due on the quotation.")


class QuoteTerms(BaseModel):
    """The terms printed at the foot of the caller's manual quotations (an agency's own; back office: Travelian's)."""
    model_config = ConfigDict(extra="forbid")
    quote_terms: str | None = Field(None, max_length=300, description="Empty or null: nothing is printed.")


class ManualQuotationPreviewView(BaseModel):
    html: str = Field(description="The document the customer would get (the same page as its PDF and image). Nothing is saved.")
    price_lines: list[ManualPriceLine]
    fare: FlightMoney = Field(description="The cost typed, for every traveler.")
    markup: FlightMoney
    markup_percent: float | None = None
    subtotal: FlightMoney = Field(description="Every price and extra line.")
    discount: FlightMoney
    tax: FlightMoney
    total: FlightMoney
    valid_until: datetime = Field(description="Send it back to save the quotation exactly as previewed.")


class QuotationRevise(BaseModel):
    manual: ManualQuotationCreate | None = Field(None, description="Manual quotations only: everything typed, replacing what was there.")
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
    status: str | None = None
    refundable: bool | None = Field(None, description="Whether the fare is refundable, as the fare showed it when quoted; null: not known.")
    # Nothing here names a supplier: a manual flight carries only what is typed for the customer.


class Travelers(BaseModel):
    adults: int
    children: int
    infants: int


class Trip(BaseModel):
    origin: str
    destination: str
    departure_date: date | None = None
    return_date: date | None = None
    multi_city: bool = False
    cabin: str


class QuotationView(BaseModel):
    id: str
    product: Product = Field("flight", description="group: made from a Group Ticketing fare. umrah: a manual package quote.")
    source: Source = Field("search", description="search: a flight search; group: a group fare; manual: typed by hand.")
    price_lines: list[ManualPriceLine] | None = Field(None, description="Manual quotations: the selling price per person.")
    package: UmrahPackageView | None = Field(None, description="Umrah quotations.")
    extra_lines: list[VisaExtraLine | ServiceExtraLine | HotelExtraLine] | None = None
    subtotal: FlightMoney | None = Field(None, description="Manual quotations: before the discount.")
    discount: FlightMoney | None = None
    tax: FlightMoney | None = None
    customer_phone: str | None = None
    customer_email: str | None = None
    show_contact: bool | None = None
    received: FlightMoney | None = None
    balance: FlightMoney | None = Field(None, description="total - received.")
    show_balance: bool | None = None
    refund_note: str | None = None
    notes: str | None = None
    manual: ManualQuotationCreate | None = Field(None, description="What was typed (with costs), to edit it. Only for a manual "
                                                 "quotation the caller can change.")
    status: Status = Field(description="expired: valid_until has passed and it was not accepted.")
    expiring: bool = Field(description="Not expired, and valid for less than 2 more hours.")
    customer_name: str | None = None
    quoted_by: str = Field(description="The agency's name, or Travelian.")
    trip: Trip
    travelers: Travelers
    flights: list[QuoteFlight]
    fare: FlightMoney = Field(description="The fare as the sender's role is priced for it, when it was quoted.")
    markup: FlightMoney
    total: FlightMoney = Field(description="fare + markup: what the customer sees.")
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
    price_lines: list[ManualPriceLine] | None = None
    package: UmrahPackageView | None = None
    extra_lines: list[VisaExtraLine | ServiceExtraLine | HotelExtraLine] | None = None
    subtotal: FlightMoney | None = None
    discount: FlightMoney | None = None
    tax: FlightMoney | None = None
    customer_phone: str | None = Field(None, description="Only when the sender chose to print it.")
    customer_email: str | None = None
    received: FlightMoney | None = Field(None, description="Only when the sender chose to print the balance.")
    balance: FlightMoney | None = None
    refund_note: str | None = None
    notes: str | None = None
    valid_until: datetime
    show_per_person: bool | None = Field(None, description="false: the sender did not add the price per person to this quotation.")
    show_validity: bool | None = Field(None, description="false: the sender did not add the valid-until time to this quotation.")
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
    """A search quotation: the fare was revalidated; nothing is accepted yet. The quotation becomes Accepted when the booking made
    from it is recorded (POST /quotations/{id}/booking). A manual quotation: it is Accepted now; nothing is held, booked or
    charged, and there is no revalidation."""
    quotation: QuotationView
    revalidation: Revalidation | None = None
