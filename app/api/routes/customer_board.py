"""Customer board (travelian#474): enquiries with a stage and a follow-up date. An agency's users see their agency's cards;
back office sees Travelian's own. Nothing here holds supplier, cost or margin data."""

import logging
from datetime import date, datetime
from typing import Annotated
from zoneinfo import ZoneInfo

from fastapi import APIRouter, HTTPException, Path, Response
from sqlalchemy.exc import SQLAlchemyError
from starlette.concurrency import run_in_threadpool

from app.core.agency_user import BookingViewer, agency_id_of
from app.core.config import settings
from app.db import customer_board as store, quotations as quotation_store
from app.schemas.customer_board import Board, BoardCard, BoardCardCreate, BoardCardUpdate, BoardQuotation
from app.services import quotations as quotation_service

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/customer-board", tags=["customer board"],
                   responses={401: {"description": "Not signed in."}, 403: {"description": "Role may not use the customer board."},
                              503: {"description": "The customer board is not available right now."}})
CardId = Annotated[str, Path(pattern=r"^[0-9a-f-]{36}$")]


def today() -> date:
    return datetime.now(ZoneInfo(settings.dashboard_timezone)).date()


async def _db(call, *args):
    try:
        return await run_in_threadpool(call, *args)
    except store.LinkRefused as error:
        raise HTTPException(422, error.message) from None
    except SQLAlchemyError:
        logger.error("Customer board unavailable")
        raise HTTPException(503, "The customer board is not available right now.") from None


def _view(card: store.Card, viewer) -> BoardCard:
    quotation = None
    if card.quotation_id and (found := quotation_store.get(card.quotation_id)):
        shown = quotation_service.view(found, viewer)
        quotation = BoardQuotation(id=found.id, origin=shown.trip.origin, destination=shown.trip.destination,
                                   total=shown.total, status=shown.status)
    return BoardCard(id=card.id, customer_name=card.customer_name, phone=card.phone, email=card.email, person_id=card.person_id,
                     quotation=quotation, stage=card.stage, follow_up_on=card.follow_up_on, note=card.note,  # type: ignore[arg-type]
                     pnr=card.pnr, ticket_by=card.ticket_by,
                     ticket_remind_hours=(card.ticket_remind_hours or store.REMIND_HOURS) if card.ticket_by else None,
                     updated_at=card.updated_at)


def _check_limit(values: dict) -> None:
    limit = values.get("ticket_by")
    if limit is not None and limit <= datetime.now(limit.tzinfo):
        raise HTTPException(422, "The ticketing time limit has already passed. Enter a later date and time.")


@router.get("", response_model=Board, response_model_exclude_none=True)
async def get_board(viewer: BookingViewer):
    """Every card in the caller's scope, the earliest follow-up first."""
    cards = await _db(store.listing, agency_id_of(viewer))
    return Board(cards=await _db(lambda: [_view(card, viewer) for card in cards]), today=today())


@router.post("", response_model=BoardCard, response_model_exclude_none=True, status_code=201,
             responses={422: {"description": "A missing name, a bad value, a passed time limit, or a customer or quotation that isn't the caller's."}})
async def create_card(body: BoardCardCreate, viewer: BookingViewer):
    _check_limit(body.model_dump())
    card = await _db(store.create, agency_id_of(viewer), viewer.user_id, body.model_dump())
    return await _db(_view, card, viewer)


@router.patch("/{card_id}", response_model=BoardCard, response_model_exclude_none=True,
              responses={404: {"description": "No such card."}, 422: {"description": "A bad value or link."}})
async def update_card(card_id: CardId, body: BoardCardUpdate, viewer: BookingViewer):
    changes = body.model_dump(exclude_unset=True)
    for required in ("customer_name", "stage"):
        if required in changes and changes[required] is None:
            raise HTTPException(422, "A card needs a customer name and a stage.")
    _check_limit(changes)
    card = await _db(store.update, agency_id_of(viewer), card_id, changes)
    if card is None:
        raise HTTPException(404, "No such card.")
    return await _db(_view, card, viewer)


@router.delete("/{card_id}", status_code=204, responses={404: {"description": "No such card."}})
async def delete_card(card_id: CardId, viewer: BookingViewer):
    if not await _db(store.delete, agency_id_of(viewer), card_id):
        raise HTTPException(404, "No such card.")
    return Response(status_code=204)
