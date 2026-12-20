"""Hotels (spec v3.0 Search > Hotels). Sign-in required: internal or agency role (customers 403).

What each caller receives is decided in app.services.hotel_search (D23): opaque IDs and the selling
price for everyone; provider name and supplier cost only with permission; supplier hashes never.
"""

from typing import Annotated

from fastapi import APIRouter, Depends
from fastapi.responses import JSONResponse

from app.core.agency_user import AgencyViewer, require_booking_user
from app.core.field_visibility import BackOfficeUser, require_search_viewer
from app.schemas.hotels import DestinationSuggestRequest, DestinationSuggestView, HotelSearchRequest, HotelSearchView
from app.services import hotel_bookings, hotel_search
from app.services.hotel_bookings import HotelBookingView, HotelBookRequest, HotelPriceCheckRequest, HotelQuoteView

router = APIRouter(
    prefix="/hotels",
    tags=["hotels"],
    responses={401: {"description": "Not signed in."}, 403: {"description": "Role may not search."}},
)
Viewer = Annotated[BackOfficeUser, Depends(require_search_viewer)]


@router.post(
    "/destinations", response_model=DestinationSuggestView,
    responses={502: {"description": "Supplier failed."}, 503: {"description": "Hotel search isn't connected."}},
)
async def suggest_destinations(request: DestinationSuggestRequest, viewer: Viewer) -> DestinationSuggestView:
    """Cities, regions and hotels matching the text, for the Destination field."""
    return await hotel_search.suggest(request.query)


@router.post(
    "/search", response_model=HotelSearchView, response_model_exclude_none=True,
    responses={422: {"description": "Invalid stay, or destination not found."}},
)
async def search_hotels(request: HotelSearchRequest, viewer: Viewer) -> HotelSearchView:
    """Hotels with their rates, cheapest first. Rate IDs stay valid until expires_at, for the user who searched."""
    return await hotel_search.search(request, viewer)


def _error(error: hotel_bookings.HotelBookingError) -> JSONResponse:
    return JSONResponse({"detail": error.message, "code": error.code}, status_code=error.status)


@router.post(
    "/price-check", response_model=HotelQuoteView, response_model_exclude_none=True,
    responses={404: {"description": "Search or rate expired."}, 409: {"description": "Room gone, or no Rs price."},
               502: {"description": "Supplier failed."}},
)
async def price_check(request: HotelPriceCheckRequest, viewer: Viewer):
    """The final price of one room from a search (gateway#97), before booking. The quote is valid for 30 minutes."""
    try:
        return await hotel_bookings.price_check(request, viewer)
    except hotel_bookings.HotelBookingError as error:
        return _error(error)


@router.post(
    "/bookings", response_model=HotelBookingView, status_code=201,
    responses={404: {"description": "Quote expired."}, 409: {"description": "Price changed, or hotel booking is off."},
               422: {"description": "Guest names don't match the rooms."}},
)
async def book_hotel(request: HotelBookRequest, viewer: Annotated[BackOfficeUser, Depends(require_booking_user)]):
    """Book the quoted room at the hotel supplier now, on Travelian's balance (staff). The customer pays Travelian; record
    it on the booking's Payments tab. status 'processing': the hotel is still confirming; the booking updates itself."""
    try:
        if isinstance(viewer, AgencyViewer):
            return await hotel_bookings.agency_book(request, viewer)  # paid from the agency's wallet
        return await hotel_bookings.staff_book(request, viewer)
    except hotel_bookings.HotelBookingError as error:
        return _error(error)
