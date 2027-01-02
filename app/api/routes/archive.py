"""Super Admin only: archive (soft delete) and restore bookings, quotations and customers. Ticket Sale Entries keep Void."""

from __future__ import annotations

from datetime import datetime
from typing import Annotated, Literal

from fastapi import APIRouter, Depends, HTTPException, Path
from pydantic import BaseModel
from starlette.concurrency import run_in_threadpool

from app.core.field_visibility import BackOfficeUser, require_super_admin
from app.db import archive as store

router = APIRouter(prefix="/admin/archive", tags=["archive"])

Kind = Literal["booking", "quotation", "customer"]
Viewer = Annotated[BackOfficeUser, Depends(require_super_admin)]
RecordId = Annotated[str, Path(max_length=64, description="The booking reference, or the quotation's or customer's id.")]


class ArchivedRecord(BaseModel):
    id: str
    label: str
    agency_name: str | None = None
    archived_at: datetime
    archived_by: str | None = None


class ArchivedList(BaseModel):
    items: list[ArchivedRecord]


async def _call(function, *args):
    try:
        return await run_in_threadpool(function, *args)
    except store.ArchiveError as error:
        raise HTTPException(error.status, {"code": error.code, "message": error.message}) from None


@router.get("/{kind}", response_model=ArchivedList)
async def archived(viewer: Viewer, kind: Kind):
    return ArchivedList(items=[ArchivedRecord(**row) for row in await _call(store.listing, kind)])


@router.post("/{kind}/{record_id}", status_code=204, responses={404: {}, 409: {}, 503: {}})
async def archive(viewer: Viewer, kind: Kind, record_id: RecordId):
    await _call(store.set_archived, kind, record_id, viewer.user_id, True)


@router.post("/{kind}/{record_id}/restore", status_code=204, responses={404: {}, 409: {}, 503: {}})
async def restore(viewer: Viewer, kind: Kind, record_id: RecordId):
    await _call(store.set_archived, kind, record_id, viewer.user_id, False)
