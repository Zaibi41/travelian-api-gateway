"""Partner (machine client) search requests and responses (docs/api/partner-api.md).

The responses are allow-lists: they are filled from the portal's own search views and keep only the fields named here,
so a field added to a portal view is never sent to partners until it is added here too. Left out on purpose: supplier
names, cost and margin, Testing labels, booking details, flight and fare IDs (nothing can be priced or booked), and hotel
photos (their addresses name the hotel supplier).
"""

from __future__ import annotations

from datetime import date, datetime
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field

from app.schemas.flights import FlightSearchRequest
from app.schemas.hotels import DestinationSuggestRequest, HotelMoney, HotelSearchRequest
from app.schemas.live_flights import FlightMoney, PassengerPrice, SegmentView


class PartnerFlightSearchRequest(FlightSearchRequest):
    model_config = ConfigDict(extra="forbid")
    currency: Literal["PKR"] = "PKR"


class PartnerHotelSearchRequest(HotelSearchRequest):
    model_config = ConfigDict(extra="forbid")


class PartnerDestinationRequest(DestinationSuggestRequest):
    model_config = ConfigDict(extra="forbid")


class PartnerHotelRatesRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    search_id: str = Field(min_length=8, max_length=64)
    hotel_id: str = Field(min_length=8, max_length=64)


class PartnerFare(BaseModel):
    name: str
    meal: str | None = None
    baggage: str | None = None
    baggage_detail: str | None = None
    refund: str | None = None
    refundable: bool | None = None
    selling_price: FlightMoney | None = Field(None, description="Per adult.")
    total_price: FlightMoney | None = Field(None, description="Every traveler searched.")
    passenger_prices: list[PassengerPrice] | None = None
    base_total: FlightMoney | None = None
    taxes_total: FlightMoney | None = None
    original_total: FlightMoney | None = Field(None, description="Only on a discounted fare: the total before the discount.")
    saving: FlightMoney | None = None


class PartnerFlight(BaseModel):
    airline_code: str | None = None
    airline_name: str | None = None
    flight_number: str | None = None
    departure_local: str | None = None
    arrival_local: str | None = None
    duration_minutes: int | None = None
    stops: int | None = None
    stop_cities: list[str] = []
    segments: list[SegmentView] = []
    fares: list[PartnerFare] = Field(description="Empty inside an itinerary: its prices are the itinerary's fares.")


class PartnerJourney(BaseModel):
    direction: Literal["outbound", "return"]
    origin: str
    destination: str
    flights: list[PartnerFlight]


class PartnerLegFare(BaseModel):
    name: str
    baggage: str | None = None
    baggage_detail: str | None = None
    refund: str | None = None
    refundable: bool | None = None
    selling_price: FlightMoney | None = None
    total_price: FlightMoney | None = None


class PartnerItineraryFare(BaseModel):
    name: str
    legs: list[PartnerLegFare]
    refundable: bool | None = None
    selling_price: FlightMoney | None = None
    total_price: FlightMoney | None = None
    passenger_prices: list[PassengerPrice] | None = None
    base_total: FlightMoney | None = None
    taxes_total: FlightMoney | None = None
    original_total: FlightMoney | None = None
    saving: FlightMoney | None = None


class PartnerItinerary(BaseModel):
    flights: list[PartnerFlight]
    fares: list[PartnerItineraryFare]


class PartnerFlightSearchView(BaseModel):
    expires_at: datetime = Field(description="Prices are good until then at the latest; they are not held.")
    status: Literal["complete", "unavailable"]
    notice: str | None = None
    journeys: list[PartnerJourney]
    itineraries: list[PartnerItinerary] | None = Field(None, description="Flights priced together (multi-city, and some returns).")


class PartnerDestination(BaseModel):
    kind: Literal["region", "hotel"]
    id: int | None = None
    name: str
    region_type: str | None = None
    country_code: str | None = None


class PartnerDestinationView(BaseModel):
    destinations: list[PartnerDestination]


class PartnerRate(BaseModel):
    id: str
    room_type: str
    board: str
    nights: int
    total: HotelMoney
    per_night: HotelMoney
    cancellation: Literal["free_until", "non_refundable", "charges_apply"]
    free_cancellation_until: datetime | None = None


class PartnerHotel(BaseModel):
    id: str
    name: str
    star_rating: int | None = None
    city: str | None = None
    country_code: str | None = None
    address: str | None = None
    rates: list[PartnerRate]


class PartnerHotelSearchView(BaseModel):
    search_id: str
    expires_at: datetime
    status: Literal["complete", "unavailable"]
    notice: str | None = None
    destination: str
    hotels: list[PartnerHotel]


class PartnerHotelRatesView(BaseModel):
    expires_at: datetime
    check_in: date
    check_out: date
    hotel: PartnerHotel
