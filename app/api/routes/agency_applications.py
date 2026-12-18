from typing import Annotated

from fastapi import APIRouter, Depends
from starlette.concurrency import run_in_threadpool

from app.core.authentication import AuthenticatedUser, require_authenticated_user
from app.db.agency_applications import create_application, get_application
from app.services import notifications
from app.schemas.agency_applications import (
    AgencyApplicationRequest,
    AgencyApplicationResponse,
)

router = APIRouter(prefix="/agencies/applications", tags=["agency applications"])
User = Annotated[AuthenticatedUser, Depends(require_authenticated_user)]


@router.post("", response_model=AgencyApplicationResponse, status_code=201)
async def submit_agency_application(body: AgencyApplicationRequest, user: User):
    created = await run_in_threadpool(create_application, user, body)
    await notifications.agency_application(agency_id=created.agency_id, agency_name=created.agency_name, contact_name=body.contact_name,
                                           contact_email=str(body.contact_email), contact_phone=body.contact_phone)
    return created


@router.get("/me", response_model=AgencyApplicationResponse)
async def applicant_status(user: User):
    return await run_in_threadpool(get_application, user)
