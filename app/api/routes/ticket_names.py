"""Ticket names for passengers with one name on the passport (Zaibi41/travelian#333).

- Airline rules: how each airline writes such a name on the ticket, with the source and the date checked. Back office reads
  them; changing them needs the manage people permission. An airline without a rule counts as "no rule".
- Ticket-name preview: before booking, the final ticket name per passenger and airline for staff to confirm, any stop
  (no rule, airlines that differ) and the UAE warning. The hold itself checks all of it again.
"""

from __future__ import annotations

from datetime import date
from typing import Annotated, Literal

from fastapi import APIRouter, Depends, Path
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field
from starlette.concurrency import run_in_threadpool

from app.core.field_visibility import MANAGE_PEOPLE, BackOfficeUser, require_back_office
from app.db import saved_people, ticket_name_rules as store
from app.schemas.saved_people import Title
from app.services import live_flights, ticket_names

router = APIRouter(prefix="/admin/airline-ticket-name-rules", tags=["ticket names"],
                   responses={401: {}, 403: {"description": "Not back office, or missing the manage people permission."}})
preview_router = APIRouter(prefix="/live-ticketing/flights", tags=["ticket names"], responses={401: {}, 403: {}})
Viewer = Annotated[BackOfficeUser, Depends(require_back_office)]
AirlineCode = Annotated[str, Path(min_length=2, max_length=3, pattern=r"^[A-Za-z0-9]{2,3}$")]


class TicketNameRule(BaseModel):
    airline_code: str
    airline_name: str
    filler: Literal["FNU", "LNU"] = Field(description="FNU: the passport name is the surname and FNU the given name (Aqsa -> AQSA/FNU). "
                                                     "LNU: the passport name is the given name and LNU the surname.")
    source: str = Field(description="Where the rule comes from (the airline, the supplier, or a written confirmation).")
    checked_on: date = Field(description="The date the rule was checked.")


class TicketNameRuleList(BaseModel):
    rules: list[TicketNameRule]
    can_edit: bool = Field(description="The caller may add, change and delete rules (manage people).")


class TicketNameRuleInput(BaseModel):
    airline_name: str = Field(min_length=2, max_length=80)
    filler: Literal["FNU", "LNU"]
    source: str = Field(min_length=3, max_length=300)
    checked_on: date


def _view(rule: store.Rule) -> TicketNameRule:
    return TicketNameRule(airline_code=rule.airline_code, airline_name=rule.airline_name, filler=rule.filler,  # type: ignore[arg-type]
                          source=rule.source, checked_on=rule.checked_on)


def _refuse(status: int, code: str, message: str) -> JSONResponse:
    return JSONResponse({"detail": message, "code": code}, status_code=status)


@router.get("", response_model=TicketNameRuleList)
async def list_rules(viewer: Viewer):
    return TicketNameRuleList(rules=[_view(r) for r in await run_in_threadpool(store.list_rules)], can_edit=viewer.can(MANAGE_PEOPLE))


@router.put("/{airline_code}", response_model=TicketNameRule, responses={422: {"description": "Checked date in the future."}})
async def save_rule(viewer: Viewer, airline_code: AirlineCode, body: TicketNameRuleInput):
    """Add the airline's rule, or change it."""
    if not viewer.can(MANAGE_PEOPLE):
        return _refuse(403, "not_allowed", "Changing ticket-name rules requires the manage people permission.")
    if body.checked_on > date.today():
        return _refuse(422, "checked_on_future", "The checked date can't be in the future.")
    rule = await run_in_threadpool(store.save_rule, viewer.user_id, airline_code, body.airline_name.strip(), body.filler, body.source.strip(), body.checked_on)
    return _view(rule)


@router.delete("/{airline_code}", status_code=204, responses={404: {"description": "No rule for this airline."}})
async def delete_rule(viewer: Viewer, airline_code: AirlineCode):
    if not viewer.can(MANAGE_PEOPLE):
        return _refuse(403, "not_allowed", "Changing ticket-name rules requires the manage people permission.")
    if not await run_in_threadpool(store.delete_rule, airline_code):
        return _refuse(404, "rule_not_found", "No rule for this airline.")


class PreviewPassenger(BaseModel):
    position: int = Field(ge=0, le=8, description="The passenger's place in the hold request, from 0.")
    traveler_id: str = Field(min_length=8, max_length=36, description="The saved person; the gateway reads the passport name from it.")
    title: Title | None = None


class TicketNamePreviewRequest(BaseModel):
    quote_id: str = Field(min_length=8, max_length=64)
    passengers: list[PreviewPassenger] = Field(min_length=1, max_length=9)


class AirlineTicketName(BaseModel):
    airline_code: str
    airline_name: str | None = None
    rule_found: bool
    ticket_name: str | None = None
    source: str | None = None
    checked_on: date | None = None


class PassengerTicketName(BaseModel):
    position: int
    passport_name: str
    status: Literal["ok", "no_rule", "differs"]
    ticket_name: str | None = Field(None, description="The final ticket name, when every airline's rule gives the same.")
    message: str | None = Field(None, description="Why booking stops (no_rule, differs): confirm with the airline or supplier.")
    airlines: list[AirlineTicketName]


class TicketNamePreview(BaseModel):
    passengers: list[PassengerTicketName]
    warnings: list[str] = Field(default_factory=list, description="e.g. the UAE warning for a single-name passenger.")
    can_continue: bool = Field(description="False while any passenger has no rule or the airlines differ: nothing can be booked.")


@preview_router.post("/ticket-names", response_model=TicketNamePreview, response_model_exclude_none=True,
                     responses={404: {"description": "Quote expired or saved person not found."}})
async def preview_ticket_names(viewer: Viewer, body: TicketNamePreviewRequest):
    quote = live_flights.get_quote(body.quote_id, viewer.user_id)
    if quote is None:
        return _refuse(404, "quote_expired", "The revalidated fare has expired. Revalidate again.")
    singles = []
    for passenger in body.passengers:
        try:
            person = await run_in_threadpool(saved_people.load_contact, None, passenger.traveler_id)
        except saved_people.PeopleError as error:
            return _refuse(error.status, error.code, error.message)
        if person.passport_single_name:
            singles.append((passenger.position, (person.first_name or person.last_name).strip(), passenger.title or person.title))
    airlines = ticket_names.airlines_of(quote.refs)
    results = await run_in_threadpool(ticket_names.for_passengers, singles, airlines)
    views = [PassengerTicketName(
        position=r.position, passport_name=r.passport_name, status=r.status, ticket_name=r.ticket_name, message=r.message,  # type: ignore[arg-type]
        airlines=[AirlineTicketName(airline_code=a.airline_code, airline_name=a.airline_name, rule_found=a.rule_found, ticket_name=a.ticket_name,
                                    source=a.source, checked_on=a.checked_on) for a in r.airlines]) for r in results]
    warnings = [ticket_names.UAE_WARNING] if views and ticket_names.uae_trip(quote.request, quote.refs) else []
    return TicketNamePreview(passengers=views, warnings=warnings, can_continue=all(v.status == "ok" for v in views))
