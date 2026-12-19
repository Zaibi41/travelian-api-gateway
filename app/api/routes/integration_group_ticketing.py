"""Scoped agency-machine entry points reuse existing group aggregation."""

from typing import Annotated

from fastapi import APIRouter, Depends
from starlette.concurrency import run_in_threadpool

from app.api.routes.group_ticketing import GroupSearchRequest, inventory_for, search_for
from app.core.agency_user import AgencyViewer
from app.core.field_visibility import NONE
from app.db import agency_access
from app.services.group_ticketing_view import GroupInventoryView
from app.core.authentication import AuthenticatedMachine
from app.core.config import settings
from app.core.integration_security import authorize_machine, require_machine
from app.core.partner_limit import check_partner_limit


async def require_search(
    machine: Annotated[AuthenticatedMachine, Depends(require_machine)],
):
    """The integration's agency, as a viewer: its own providers only (issue 378)."""
    agency_id = str(await authorize_machine(machine, settings.integration_search_scope))
    check_partner_limit(machine)
    providers = await run_in_threadpool(agency_access.allowed_for_agency, agency_id)
    return AgencyViewer(user_id=machine.client_id, role="agency_owner", visibility=NONE, agency_id=agency_id, providers=providers)


Agency = Annotated[AgencyViewer, Depends(require_search)]


router = APIRouter(
    prefix="/integrations/group-ticketing",
    tags=["agency integrations"],
)


# The owner does not share these with partners: seat counts, owned or supplier stock, and a field only one supplier sends.
NOT_FOR_PARTNERS = {"data": {"__all__": {"tickets": {"__all__": {"stock", "sold", "remaining", "needs_passport_issue_date"}}}}}


# Agency machines: the agency view (no supplier, cost or raw supplier fields; D23).
@router.get("/inventory", response_model=GroupInventoryView, response_model_exclude_none=True,
            response_model_exclude=NOT_FOR_PARTNERS)
async def inventory(agency: Agency):
    return await inventory_for(NONE, "b2b", agency)


@router.post("/search", response_model=GroupInventoryView, response_model_exclude_none=True,
            response_model_exclude=NOT_FOR_PARTNERS)
async def search(body: GroupSearchRequest, agency: Agency):
    return await search_for(body, NONE, "b2b", agency)
