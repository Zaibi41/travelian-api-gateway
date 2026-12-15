"""An agency's logo, printed on its own itineraries and e-tickets.

Read by the agency owner and staff; set and removed by the agency owner only. PNG or JPEG, at most 512 KB, checked from the
file's own bytes. The agency is always the caller's own (from the verified token), never taken from the request.
"""

import logging
from typing import Annotated

from fastapi import APIRouter, HTTPException, Request
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import Response

from app.api.routes.agency_dashboard import Viewer
from app.db import agency_logos

logger = logging.getLogger(__name__)

router = APIRouter(
    prefix="/agency/logo", tags=["agency logo"],
    responses={403: {"description": "Not an agency user with an active agency (or, to change it, not the agency owner)."}},
)


def _owner(viewer) -> None:
    if viewer.role != "agency_owner":
        raise HTTPException(403, "Only the agency owner can change the logo.")


@router.get("", response_class=Response, responses={200: {"content": {"image/png": {}, "image/jpeg": {}}}, 404: {"description": "No logo set."}})
async def read_logo(viewer: Viewer):
    found = await run_in_threadpool(agency_logos.get, viewer.agency_id)
    if found is None:
        raise HTTPException(404, "No logo has been set.")
    media, content = found
    return Response(content, media_type=media, headers={"Cache-Control": "private, no-cache", "X-Content-Type-Options": "nosniff"})


@router.put(
    "", status_code=204,
    openapi_extra={"requestBody": {"required": True, "content": {"image/png": {"schema": {"type": "string", "format": "binary"}},
                                                               "image/jpeg": {"schema": {"type": "string", "format": "binary"}}}}},
    responses={413: {"description": "Larger than 512 KB."}, 422: {"description": "Not a PNG or JPEG image."}},
)
async def set_logo(viewer: Viewer, request: Request):
    """The request body is the image file itself (Content-Type image/png or image/jpeg)."""
    _owner(viewer)
    declared = request.headers.get("content-length")
    if declared and declared.isdigit() and int(declared) > agency_logos.MAX_BYTES:
        raise HTTPException(413, "The logo is larger than 512 KB. Use a smaller PNG or JPEG.")
    data = bytearray()
    async for chunk in request.stream():
        data += chunk
        if len(data) > agency_logos.MAX_BYTES:
            raise HTTPException(413, "The logo is larger than 512 KB. Use a smaller PNG or JPEG.")
    try:
        await run_in_threadpool(agency_logos.put, viewer.agency_id, bytes(data), viewer.user_id)
    except agency_logos.LogoRefused as error:
        raise HTTPException(error.status, error.message) from None
    logger.info("Agency logo set", extra={"agency_id": viewer.agency_id})
    return Response(status_code=204)


@router.delete("", status_code=204)
async def remove_logo(viewer: Viewer):
    _owner(viewer)
    await run_in_threadpool(agency_logos.delete, viewer.agency_id)
    return Response(status_code=204)
