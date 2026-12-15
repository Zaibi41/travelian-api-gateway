"""An agency owner's staff management (Users): the agency's people, add Agency Staff, switch off or on, reset a password.

Agency owner only, own agency only (from the verified token). No role changes and no other agency's people."""

from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, HTTPException
from fastapi.concurrency import run_in_threadpool
from pydantic import BaseModel, ConfigDict, EmailStr, Field, field_validator

from app.api.routes.agency_admin import AgencyUser
from app.api.routes.agency_dashboard import AgencyViewer, Viewer
from app.db import agency_staff as store

router = APIRouter(prefix="/agency/staff", tags=["agency staff"],
                   responses={403: {"description": "Only the agency owner can manage staff."}})


class StaffInvite(BaseModel):
    model_config = ConfigDict(extra="forbid")
    email: EmailStr = Field(max_length=254)
    name: str = Field(min_length=1, max_length=200)

    @field_validator("name")
    @classmethod
    def clean(cls, value: str) -> str:
        value = value.strip()
        if not value:
            raise ValueError("Enter the name.")
        return value


class StaffStatus(BaseModel):
    model_config = ConfigDict(extra="forbid")
    active: bool


def _owner(viewer: AgencyViewer) -> AgencyViewer:
    if viewer.role != "agency_owner":
        raise HTTPException(403, "Only the agency owner can manage staff.")
    return viewer


@router.get("", response_model=list[AgencyUser])
async def agency_staff(viewer: Viewer):
    _owner(viewer)
    return await run_in_threadpool(store.staff, viewer.agency_id)


@router.post("", response_model=list[AgencyUser], status_code=201,
             responses={409: {"description": "This email can't be added."}})
async def add_staff(body: StaffInvite, viewer: Viewer):
    """Add an Agency Staff member: they get an emailed temporary password."""
    _owner(viewer)
    return await run_in_threadpool(store.invite, viewer.agency_id, viewer.user_id, str(body.email), body.name)


@router.patch("/{user_id}/status", response_model=list[AgencyUser])
async def staff_status(user_id: UUID, body: StaffStatus, viewer: Viewer):
    _owner(viewer)
    return await run_in_threadpool(store.set_active, viewer.agency_id, viewer.user_id, str(user_id), body.active)


@router.post("/{user_id}/reset-password", status_code=204)
async def staff_reset_password(user_id: UUID, viewer: Viewer):
    _owner(viewer)
    await run_in_threadpool(store.reset_password, viewer.agency_id, viewer.user_id, str(user_id))
