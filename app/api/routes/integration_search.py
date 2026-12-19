"""Partner (machine client) flight and hotel search: the portal's own search services, seen as the client's agency.

Search only: nothing here prices, quotes, holds, books or tickets. Each product has its own opt-in scope.
"""

from datetime import datetime, timezone
from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException
from starlette.concurrency import run_in_threadpool

from app.core.agency_user import PartnerViewer
from app.core.authentication import AuthenticatedMachine
from app.core.config import settings
from app.core.field_visibility import NONE
from app.core.integration_security import authorize_machine, require_machine
from app.core.partner_limit import check_partner_limit
from app.db import agency_access
from app.schemas import partner
from app.services import hotel_search, live_flights, suppliers


def _require(scope_setting: str):
    async def dependency(machine: Annotated[AuthenticatedMachine, Depends(require_machine)]) -> PartnerViewer:
        """The client's agency as a viewer (the agency comes from the registry, never from the request)."""
        agency_id = str(await authorize_machine(machine, getattr(settings, scope_setting)))
        check_partner_limit(machine)
        providers = await run_in_threadpool(agency_access.allowed_for_agency, agency_id)
        return PartnerViewer(user_id=f"partner:{machine.client_id}", role="agency_owner", visibility=NONE,
                             agency_id=agency_id, providers=providers)

    return dependency


Flights = Annotated[PartnerViewer, Depends(_require("integration_flight_search_scope"))]
Hotels = Annotated[PartnerViewer, Depends(_require("integration_hotel_search_scope"))]

router = APIRouter(
    prefix="/integrations",
    tags=["agency integrations"],
    responses={401: {"description": "Missing, invalid or expired token."}, 403: {"description": "Integration access denied."},
               429: {"description": "Too many requests."}, 503: {"description": "Not configured."}},
)


@router.post("/flights/search", response_model=partner.PartnerFlightSearchView, response_model_exclude_none=True)
async def search_flights(body: partner.PartnerFlightSearchRequest, viewer: Flights):
    view = await live_flights.search(body, viewer)
    return partner.PartnerFlightSearchView.model_validate(view.model_dump())


@router.post("/hotels/destinations", response_model=partner.PartnerDestinationView, response_model_exclude_none=True)
async def hotel_destinations(body: partner.PartnerDestinationRequest, viewer: Hotels):
    await suppliers.current()
    view = await hotel_search.suggest(body.query, viewer=viewer)
    return partner.PartnerDestinationView.model_validate(view.model_dump())


@router.post("/hotels/search", response_model=partner.PartnerHotelSearchView, response_model_exclude_none=True)
async def search_hotels(body: partner.PartnerHotelSearchRequest, viewer: Hotels):
    view = await hotel_search.search(body, viewer)
    return partner.PartnerHotelSearchView.model_validate(view.model_dump())


@router.post("/hotels/rates", response_model=partner.PartnerHotelRatesView, response_model_exclude_none=True,
             responses={404: {"description": "Search expired or hotel not in it."}})
async def hotel_rates(body: partner.PartnerHotelRatesRequest, viewer: Hotels):
    """One hotel's rates from this client's own search; no supplier call and no new price."""
    await suppliers.current()
    session = hotel_search.get_session(body.search_id, viewer.user_id)
    hotel = session.views.get(body.hotel_id) if session else None
    # Checked again: the agency's providers or a provider's status may have changed since the search.
    rates = [rate for rate in (hotel.rates if hotel else []) if suppliers.visible_to(session.rates[rate.id].supplier, viewer)]
    if not rates:
        raise HTTPException(404, "This search has expired. Search again.")
    return partner.PartnerHotelRatesView(
        expires_at=datetime.fromtimestamp(session.expires_at, timezone.utc), check_in=session.request.check_in,
        check_out=session.request.check_out,
        hotel=partner.PartnerHotel.model_validate(hotel.model_copy(update={"rates": rates}).model_dump()))
