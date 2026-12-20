from __future__ import annotations

from datetime import date, datetime
from typing import Annotated, Any, Literal
from uuid import UUID, uuid4

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from app.core.booking_security import require_booking_authorization
from app.services import suppliers
from app.core.field_visibility import BackOfficeUser, FieldVisibility, require_search_viewer
from app.services.group_ticketing_view import GroupInventoryView, GroupSearchView, GroupTicketView, Party, SearchValidity, inventory_view, supplier_cost, ticket_view
from app.core.config import settings
from app.services.group_ticketing import (
    GroupInventoryUnavailable,
    TicketNotFound,
    fetch_all_group_inventory,
    for_viewer,
    ticket_hidden_for,
    filter_group_inventory,
    find_ticket,
)
from app.schemas.flights import VendorIssue, VendorResult
from app.services.flight_pricing_rules import channel_for
from app.core.agency_user import pricing_agency_of
from app.services.vendor_fanout import gather_vendor_calls
from app.vendors.group_ticketing.dhillu_sahi.auth import DhilluSahiAuthClient, DhilluSahiAuthError

# Sign-in required (internal or agency role; customers get 403). What each caller
# receives is decided in app.services.group_ticketing_view (D23).
router = APIRouter(
    prefix="/group-ticketing",
    tags=["group ticketing"],
    responses={401: {"description": "Not signed in."}, 403: {"description": "Role may not search."}},
)
Viewer = Annotated[BackOfficeUser, Depends(require_search_viewer)]
VENDOR_NAME = "dhillu_sahi"


class GroupQuoteRequest(BaseModel):
    origin: str = Field(min_length=3, max_length=3, examples=["KHI"])
    destination: str = Field(min_length=3, max_length=3, examples=["DXB"])
    departure_date: date
    return_date: date | None = None
    passenger_count: int = Field(ge=10, le=500)
    cabin: Literal["economy", "premium_economy", "business", "first"] = "economy"
    currency: str = Field(default="PKR", min_length=3, max_length=3)
    contact_email: str = Field(pattern=r"^[^\s@]+@[^\s@]+\.[^\s@]+$")

    @field_validator("origin", "destination", "currency", mode="before")
    @classmethod
    def uppercase_codes(cls, value: str) -> str:
        return value.upper() if isinstance(value, str) else value


class GroupQuoteAcknowledgement(BaseModel):
    request_id: str
    status: Literal["received"]
    message: str


class GroupSearchRequest(BaseModel):
    """Any one of origin, destination or departure date is enough; the others may be left out (or null)."""

    origin: str | None = Field(None, min_length=3, max_length=3, examples=["LHE"])
    destination: str | None = Field(None, min_length=3, max_length=3, examples=["RUH"])
    departure_date: date | None = None
    adults: int = Field(default=1, ge=1, le=9)
    # gateway#105: children (2-11) and infants (under 2, one per adult); each priced only where the supplier prices them.
    children: int = Field(default=0, ge=0, le=8)
    infants: int = Field(default=0, ge=0, le=9)

    @model_validator(mode="after")
    def one_infant_per_adult(self):
        if self.infants > self.adults:
            raise ValueError("at most one infant per adult")
        if self.adults + self.children > 9:
            raise ValueError("at most 9 adults and children together")
        # Zaibi41/travelian#330: the same limit as the Flights Travelers dropdown, every traveler counted.
        if self.adults + self.children + self.infants > 9:
            raise ValueError("at most 9 travelers in all")
        return self

    @field_validator("origin", "destination", mode="before")
    @classmethod
    def normalize_airport_codes(cls, value: str | None) -> str | None:
        if isinstance(value, str):
            return value.strip().upper() or None
        return value

    @field_validator("departure_date", mode="before")
    @classmethod
    def empty_date_is_none(cls, value):
        return None if isinstance(value, str) and not value.strip() else value

    @model_validator(mode="after")
    def at_least_one_and_different(self):
        if not (self.origin or self.destination or self.departure_date):
            raise ValueError("enter a departure airport, an arrival airport or a departure date")
        if self.origin and self.origin == self.destination:
            raise ValueError("origin and destination must be different")
        return self


# Supplier PNRs are opaque identifiers and can include punctuation. Keep them
# unchanged, bounded, and free of whitespace/control characters.
GroupPNR = Annotated[
    str, Field(strict=True, min_length=1, max_length=32, pattern=r"^[!-~]+$")
]


class GroupAvailabilityRequest(BaseModel):
    """gateway#107: the group fare's ticket ID (GroupTicketView.id), as for a hold. The gateway looks up the fare's PNR and
    supplier price itself, so callers without the cost permission can check, and the supplier price never leaves it."""

    model_config = ConfigDict(extra="forbid")

    ticket_id: UUID
    adult: int | None = Field(default=None, ge=0, le=100)
    child: int | None = Field(default=None, ge=0, le=100)
    passenger_types: list[Literal["adult", "child", "infant"]] | None = Field(
        default=None, min_length=1, max_length=100
    )

    @model_validator(mode="after")
    def resolve_passenger_counts(self):
        if self.passenger_types is not None:
            if self.adult is not None or self.child is not None:
                raise ValueError("Use passenger_types or adult/child counts, not both")
            self.adult = self.passenger_types.count("adult")
            self.child = sum(kind in ("child", "infant") for kind in self.passenger_types)
        elif self.adult is None or self.child is None:
            raise ValueError("Both adult and child counts are required")
        if self.adult + self.child == 0:
            raise ValueError("At least one passenger is required")
        return self


class GroupAvailabilityResponse(BaseModel):
    request_id: str
    status: Literal["complete", "unavailable"]
    available: bool | None
    vendors_queried: list[str] | None = None
    vendors_succeeded: list[str] | None = None
    vendors_failed: list[VendorIssue] | None = None
    vendor_results: list[VendorResult] | None = None


class GroupBookingRequest(BaseModel):
    pnr: GroupPNR
    agent: int | None = Field(default=None, gt=0, deprecated=True)
    updated_at: str = Field(min_length=1, max_length=64)
    remarks: str = Field(default="", max_length=2000)
    titles: list[Literal["MR", "MRS", "MS", "MSTR", "MISS"]] = Field(min_length=1, max_length=100)
    firstname: list[str] = Field(min_length=1, max_length=100)
    lastname: list[str] = Field(min_length=1, max_length=100)
    dob: list[date] = Field(min_length=1, max_length=100)
    passport_no: list[str] = Field(min_length=1, max_length=100)
    passport_expiry_date: list[date] = Field(min_length=1, max_length=100)
    type: list[Literal["adult", "child", "infant"]] = Field(min_length=1, max_length=100)

    @field_validator("updated_at")
    @classmethod
    def timestamp_must_include_timezone(cls, value: str) -> str:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
        if parsed.tzinfo is None or parsed.utcoffset() is None:
            raise ValueError("updated_at must include a timezone")
        return value

    @field_validator("firstname", "lastname", "passport_no")
    @classmethod
    def passenger_values_must_not_be_blank(cls, values: list[str]) -> list[str]:
        if any(not value.strip() for value in values):
            raise ValueError("passenger fields cannot contain blank values")
        return values

    @model_validator(mode="after")
    def passenger_arrays_must_align(self):
        lengths = {
            len(self.titles), len(self.firstname), len(self.lastname), len(self.dob),
            len(self.passport_no), len(self.passport_expiry_date), len(self.type),
        }
        if len(lengths) != 1:
            raise ValueError("all passenger arrays must have the same number of entries")
        return self


class GroupBookingResponse(BaseModel):
    request_id: str
    status: Literal["complete", "unavailable"]
    booking_id: int | None
    vendors_queried: list[str]
    vendors_succeeded: list[str]
    vendors_failed: list[VendorIssue]
    vendor_results: list[VendorResult]


class BookingPassenger(BaseModel):
    model_config = ConfigDict(extra="allow")

    id: int | None = None
    title: str | None = None
    firstname: str | None = None
    lastname: str | None = None
    dob: date | None = None
    passport_no: str | None = None
    passport_expiry_date: date | None = None
    type: str | None = None
    passport_img: str | None = None
    visa_copy: str | None = None


class BookingRecord(BaseModel):
    model_config = ConfigDict(extra="allow")

    id: int
    agent: str | int | None = None
    pnr: str | None = None
    booking_date: str | None = None
    confirmed: str | int | None = None
    added_by: dict[str, Any] | None = None
    edit_by: dict[str, Any] | None = None
    cancel_by: dict[str, Any] | None = None
    total_amount: str | int | float | None = None
    final_total: str | int | float | None = None
    received_amount: str | int | float | None = None
    remaining_amount: str | int | float | None = None
    cancel_status: str | int | None = None
    cancel_at: str | None = None
    pdf_download_link: str | None = None
    pdf_view_link: str | None = None
    booking_sub: list[BookingPassenger] = Field(default_factory=list)
    payments: list[dict[str, Any]] = Field(default_factory=list)


class BookingGroupDetails(BaseModel):
    model_config = ConfigDict(extra="allow")

    id: int | None = None
    pnr: str | None = None
    price: str | None = None
    airline: dict[str, Any] | None = None
    subpart: list[dict[str, Any]] = Field(default_factory=list)


class BookingDetailsData(BaseModel):
    booking: BookingRecord
    group: BookingGroupDetails


class BookingDetailsResponse(BaseModel):
    request_id: str
    status: Literal["complete", "unavailable"]
    details: BookingDetailsData | None
    message: str | None = None
    vendors_queried: list[str]
    vendors_succeeded: list[str]
    vendors_failed: list[VendorIssue]
    vendor_results: list[VendorResult]


@router.post("/flight-quotes", response_model=GroupQuoteAcknowledgement, status_code=202, dependencies=[Depends(require_search_viewer)])
async def request_group_quote(request: GroupQuoteRequest) -> GroupQuoteAcknowledgement:
    """Accept a group quote request; sourcing workflow is not wired yet."""
    return GroupQuoteAcknowledgement(
        request_id=str(uuid4()),
        status="received",
        message="Group quote request received. A ticketing agent will follow up.",
    )


def _priced_for(viewer) -> str | None:
    """The agency whose own pricing rules apply (issue 379); inventory_for and search_for may get no viewer."""
    return None if viewer is None else pricing_agency_of(viewer)


def _searching(viewer) -> dict:
    """An agency's search calls only the agency's providers (issue 378)."""
    return {"viewer": viewer} if suppliers.is_agency(viewer) else {}


async def inventory_for(visibility: FieldVisibility, channel: str = "b2c", viewer=None) -> GroupInventoryView:
    """All group inventory from configured suppliers, as `visibility` may see it."""
    try:
        groups = await fetch_all_group_inventory(**_searching(viewer))
    except GroupInventoryUnavailable as exc:
        raise HTTPException(status_code=503, detail="Group inventory is temporarily unavailable") from exc
    await suppliers.current()
    return inventory_view(for_viewer(groups, viewer), visibility, channel, agency_id=_priced_for(viewer))


async def search_for(request: "GroupSearchRequest", visibility: FieldVisibility, channel: str = "b2c", viewer=None) -> GroupInventoryView:
    """Combined one-way inventory matching the search, as `visibility` may see it."""
    try:
        groups = await fetch_all_group_inventory(**_searching(viewer))
    except GroupInventoryUnavailable as exc:
        raise HTTPException(status_code=503, detail="Group inventory is temporarily unavailable") from exc
    await suppliers.current()
    matches = filter_group_inventory(
        for_viewer(groups, viewer), origin=request.origin, destination=request.destination, departure_date=request.departure_date,
        adults=request.adults, children=request.children, infants=request.infants,
    )
    return inventory_view(matches, visibility, channel, Party(adults=request.adults, children=request.children, infants=request.infants),
                          _priced_for(viewer))


@router.get("/inventory", response_model=GroupInventoryView, response_model_exclude_none=True)
async def fetch_group_inventory(viewer: Viewer) -> GroupInventoryView:
    """Fetch and combine all group inventory from configured suppliers."""
    return await inventory_for(viewer.visibility, channel_for(viewer.role), viewer)


@router.post("/search", response_model=GroupSearchView, response_model_exclude_none=True)
async def search_group_inventory(request: GroupSearchRequest, viewer: Viewer) -> GroupSearchView:
    """Search combined one-way inventory; adult count defaults to one."""
    view = await search_for(request, viewer.visibility, channel_for(viewer.role), viewer)
    return GroupSearchView(data=view.data, expires_at=SearchValidity.starting_now().expires_at)


@router.get("/tickets/{ticket_id}", response_model=GroupTicketView, response_model_exclude_none=True)
async def fetch_group_ticket(ticket_id: UUID, viewer: Viewer) -> GroupTicketView:
    """Select one record from refreshed inventory; no invented supplier endpoint."""
    try:
        ticket = await find_ticket(str(ticket_id), fetch_all_group_inventory)
    except TicketNotFound as exc:
        raise HTTPException(status_code=exc.status, detail=exc.message) from exc
    await suppliers.current()
    if ticket_hidden_for(ticket, viewer):
        raise HTTPException(status_code=404, detail="Ticket is not available in current inventory")
    return ticket_view(ticket, viewer.visibility, channel_for(viewer.role), agency_id=_priced_for(viewer))


@router.post("/check-availability", response_model=GroupAvailabilityResponse, response_model_exclude_unset=True)
async def check_group_availability(request: GroupAvailabilityRequest, viewer: Viewer) -> GroupAvailabilityResponse:
    if not _credentials_configured():
        issues, results = _not_configured_outcome()
        return GroupAvailabilityResponse(
            request_id=str(uuid4()), status="unavailable", available=None,
            **_availability_metadata(viewer, [], issues, results),
        )
    try:
        ticket = await find_ticket(str(request.ticket_id))
    except TicketNotFound as error:
        message = {503: "Group fares can't be checked right now. Try again in a moment.",
                   409: "This group fare changed. Search again."}.get(error.status, "This group fare is no longer available. Search again.")
        raise HTTPException(error.status, message) from None
    await suppliers.current()
    if ticket_hidden_for(ticket, viewer):
        raise HTTPException(404, "This group fare is no longer available. Search again.")
    cost = supplier_cost(ticket)
    if ticket.vendor != VENDOR_NAME or not ticket.pnr or cost is None:
        raise HTTPException(409, "Seat availability can't be checked for this group fare. Hold it to check the seats.")
    values, issues, results = await gather_vendor_calls(
        [(VENDOR_NAME, lambda: _check_dhillu_sahi_availability(ticket.pnr, request, cost))],
        empty_response_code="invalid_response",
    )
    succeeded = [result.vendor for result in results if result.status == "success"]
    return GroupAvailabilityResponse(
        request_id=str(uuid4()), status="complete" if succeeded else "unavailable",
        available=values.get(VENDOR_NAME),
        **_availability_metadata(viewer, succeeded, issues, results),
    )


def _availability_metadata(viewer: BackOfficeUser, succeeded, issues, results) -> dict:
    if not viewer.visibility.supplier_names:
        return {}
    return {"vendors_queried": [VENDOR_NAME], "vendors_succeeded": succeeded,
            "vendors_failed": issues, "vendor_results": results}


@router.post(
    "/bookings",
    response_model=GroupBookingResponse,
    dependencies=[Depends(require_booking_authorization)],
    responses={503: {"description": "Booking authorization is not configured"}},
)
async def create_group_booking(request: GroupBookingRequest) -> GroupBookingResponse:
    if not _credentials_configured():
        issues, results = _not_configured_outcome()
        return GroupBookingResponse(
            request_id=str(uuid4()), status="unavailable", booking_id=None,
            vendors_queried=[VENDOR_NAME], vendors_succeeded=[],
            vendors_failed=issues, vendor_results=results,
        )
    values, issues, results = await gather_vendor_calls(
        [(VENDOR_NAME, lambda: _create_dhillu_sahi_booking(request))],
        empty_response_code="invalid_response",
    )
    booking_id = values.get(VENDOR_NAME)
    succeeded = [result.vendor for result in results if result.status == "success"]
    return GroupBookingResponse(
        request_id=str(uuid4()), status="complete" if booking_id is not None else "unavailable",
        booking_id=booking_id, vendors_queried=[VENDOR_NAME],
        vendors_succeeded=succeeded, vendors_failed=issues, vendor_results=results,
    )


@router.post(
    "/booking-details",
    response_model=BookingDetailsResponse,
    dependencies=[Depends(require_booking_authorization)],
    responses={503: {"description": "Booking authorization is not configured"}},
)
async def fetch_booking_details(request: "BookingDetailsRequest") -> BookingDetailsResponse:
    if not _credentials_configured():
        issues, results = _not_configured_outcome()
        return BookingDetailsResponse(
            request_id=str(uuid4()), status="unavailable", details=None,
            message=None, vendors_queried=[VENDOR_NAME], vendors_succeeded=[],
            vendors_failed=issues, vendor_results=results,
        )
    values, issues, results = await gather_vendor_calls(
        [(VENDOR_NAME, lambda: _fetch_dhillu_sahi_booking(request.booking_id))],
        empty_response_code="invalid_response",
    )
    succeeded = [result.vendor for result in results if result.status == "success"]
    supplier_result = values.get(VENDOR_NAME)
    return BookingDetailsResponse(
        request_id=str(uuid4()), status="complete" if succeeded else "unavailable",
        details=supplier_result, message=supplier_result.get("message") if supplier_result else None,
        vendors_queried=[VENDOR_NAME],
        vendors_succeeded=succeeded, vendors_failed=issues, vendor_results=results,
    )


class BookingDetailsRequest(BaseModel):
    booking_id: int = Field(gt=0)


def _credentials_configured() -> bool:
    password = settings.dhillu_sahi_password
    return bool(settings.dhillu_sahi_email and password and password.get_secret_value())


def _not_configured_outcome() -> tuple[list[VendorIssue], list[VendorResult]]:
    return (
        [VendorIssue(vendor=VENDOR_NAME, code="not_configured", message="Supplier credentials are not configured.")],
        [VendorResult(vendor=VENDOR_NAME, status="failed", duration_ms=0, error_code="not_configured")],
    )


async def _authenticated_dhillu_sahi_client() -> tuple[DhilluSahiAuthClient, str]:
    client = DhilluSahiAuthClient(
        settings.dhillu_sahi_base_url,
        timeout_seconds=settings.dhillu_sahi_timeout_seconds,
    )
    password = settings.dhillu_sahi_password
    login = await client.login(
        settings.dhillu_sahi_email or "",
        password.get_secret_value() if password else "",
    )
    return client, login["token"]


async def _check_dhillu_sahi_availability(pnr: str, request: GroupAvailabilityRequest, cost) -> bool:
    """Supplier PNR and price from the ticket (server side), the counts from the caller."""
    from app.vendors.group_ticketing.dhillu_sahi.holds import listing_price

    client, token = await _authenticated_dhillu_sahi_client()
    return await client.check_availability(token, pnr=pnr, adult=request.adult, child=request.child, price=listing_price(cost))


async def _create_dhillu_sahi_booking(request: GroupBookingRequest) -> int:
    client, token = await _authenticated_dhillu_sahi_client()
    if client.agent_id is None:
        raise DhilluSahiAuthError("Supplier login did not establish an agent", error_code="agent_identity_unavailable")
    body = request.model_dump(mode="json")
    if body.get("agent") is not None and body["agent"] != client.agent_id:
        raise DhilluSahiAuthError("Requested agent does not match supplier login", error_code="agent_identity_mismatch")
    body["agent"] = client.agent_id
    return await client.add_booking(token, body)


async def _fetch_dhillu_sahi_booking(booking_id: int) -> BookingDetailsData:
    client, token = await _authenticated_dhillu_sahi_client()
    return await client.fetch_booking_details(token, booking_id)


@router.get("/calendar")
async def group_fare_calendar(viewer: Viewer, origin: str, destination: str, adults: int = 1):
    """The fare calendar for one sector (B7): each day's lowest real selling price, or no availability (D33)."""
    from app.services import group_calendar

    origin, destination = origin.strip().upper(), destination.strip().upper()
    if len(origin) != 3 or len(destination) != 3 or not 1 <= adults <= 9:
        raise HTTPException(status_code=422, detail="Choose a sector (3-letter From and To) and 1 to 9 adults.")
    try:
        groups = await fetch_all_group_inventory(**_searching(viewer))
    except GroupInventoryUnavailable as exc:
        raise HTTPException(status_code=503, detail="Group inventory is temporarily unavailable") from exc
    await suppliers.current()
    groups = for_viewer(groups, viewer)
    return group_calendar.build(groups, origin, destination, adults, date.today(), channel=channel_for(viewer.role),
                                agency_id=_priced_for(viewer)).model_dump(mode="json", exclude_none=True)
