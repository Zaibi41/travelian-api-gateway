"""Al Ayyan group inventory (read-only).

Contract: Agent API Integration Documentation (Test), read live on 2 December 2026. The API key goes in `X-Api-Token` (the
document's `x-api-key` is refused). POST /api/AgentApi/Authenticate/Login {username, password} -> {AccessToken, ExpiresIn
(seconds), RefreshToken, ...}; POST /api/AgentApi/SearchGroups {fromDate, toDate, flexible} -> {"Results": [{BookingId, Name,
AirLineName, AirLineCode ("F3"), DepartureDate, ArrivalDate, SalePrice (rupees, per adult), DepartureAirportCode,
ArrivalAirportCode, RouteCodes, Luggage ("25+07": checked + hand carry), MealNote, AvailableSeats, Routes: [{Order, FlightNo,
DepartureAirportCode, ArrivalAirportCode, DepartureDate, DepartureTime, ArrivalDate, ArrivalTime, ...}]}]}.
The group PNR and the infant price are only in GetGroupById, which isn't called (one call per group).
Holds (BookGroup): holds.py.
Credentials and tokens are never logged or returned.
"""

from __future__ import annotations

import time
from datetime import date, timedelta
from typing import Any
from urllib.parse import urlsplit

import httpx
from pydantic import BaseModel, ConfigDict, Field, ValidationError

from app.core.config import settings
from app.schemas.group_ticketing import GroupInventory, GroupLeg, GroupTicket
from app.vendors.group_ticketing.legs import mark_return
from app.vendors.group_ticketing.skypass.inventory import split_baggage

NAME = "al_ayyan"
#: How far ahead groups are searched.
SEARCH_DAYS = 365
#: Al Ayyan's test system: its seats aren't real.
TEST_HOST = "travelagency.pos247.shop"

_token: tuple[str, float] | None = None  # (access token, when to stop using it: time.monotonic())


class AlAyyanError(RuntimeError):
    def __init__(self, message: str, *, error_code: str = "upstream_error") -> None:
        super().__init__(message)
        self.error_code = error_code
        self.public_message = "Supplier request failed."


class AlAyyanRoute(BaseModel):
    model_config = ConfigDict(extra="ignore")

    Order: int | None = None
    FlightNo: str | None = None
    DepartureAirportCode: str | None = None
    ArrivalAirportCode: str | None = None
    DepartureDate: str | None = None
    DepartureTime: str | None = None
    ArrivalDate: str | None = None
    ArrivalTime: str | None = None


class AlAyyanGroup(BaseModel):
    model_config = ConfigDict(extra="ignore")

    BookingId: str = Field(min_length=1)
    AirLineName: str | None = None
    AirLineCode: str | None = None
    DepartureDate: str | None = None
    SalePrice: int | float | str | None = None
    DepartureAirportCode: str | None = None
    ArrivalAirportCode: str | None = None
    Luggage: str | None = None
    MealNote: str | None = None
    AvailableSeats: int | None = None
    Routes: list[AlAyyanRoute] = Field(default_factory=list)


def _secret(value) -> str:
    return value.get_secret_value() if value else ""


def is_configured() -> bool:
    return bool(settings.al_ayyan_base_url and _secret(settings.al_ayyan_api_token) and settings.al_ayyan_username
                and _secret(settings.al_ayyan_password))


def is_test_system() -> bool:
    return (urlsplit(settings.al_ayyan_base_url or "").hostname or "").lower() == TEST_HOST


def staff_only() -> bool:
    """Seen by Travelian's staff only: always on the test system, and until AL_AYYAN_PUBLIC_ENABLED on the live one."""
    return is_test_system() or not settings.al_ayyan_public_enabled


def _day(value: str | None) -> str | None:
    return value[:10] if value and len(value) >= 10 else None


def _clock(value: str | None) -> str | None:
    return value[:5] if value and len(value) >= 5 and value[2] == ":" else None


def _code(value: str | None) -> str | None:
    return (value or "").strip().upper() or None


def _flight_number(route: AlAyyanRoute) -> str | None:
    return (route.FlightNo or "").replace("-", "").replace(" ", "").upper() or None


def normalize(rows: list[dict[str, Any]]) -> list[GroupInventory]:
    groups = []
    for row in rows:
        group = AlAyyanGroup.model_validate(row)
        checked, hand = split_baggage(group.Luggage)
        routes = sorted(group.Routes, key=lambda route: route.Order or 0)
        legs = [GroupLeg(
            direction="outbound", flight_number=_flight_number(route), origin=_code(route.DepartureAirportCode),
            destination=_code(route.ArrivalAirportCode), departure_date=_day(route.DepartureDate), departure_time=_clock(route.DepartureTime),
            arrival_date=_day(route.ArrivalDate), arrival_time=_clock(route.ArrivalTime), baggage=checked, hand_carry=hand, meal=group.MealNote,
        ) for route in routes]
        origin, destination = _code(group.DepartureAirportCode), _code(group.ArrivalAirportCode)
        legs = mark_return(legs, destination if destination != origin else None)
        sector = f"{origin} - {destination}" if origin and destination else None
        ticket = GroupTicket(
            vendor=NAME, departure_date=_day(group.DepartureDate) or (legs[0].departure_date if legs else None), sector=sector,
            airline=group.AirLineName, price=group.SalePrice, remaining=group.AvailableSeats, meal=group.MealNote,
            baggage=checked, hand_carry=hand, legs=legs, supplier_group_id=group.BookingId,
            # Part of the ticket's identity: the supplier's own id and the flights, nothing that changes (price, seats).
            subparts=[{"booking_id": group.BookingId, **leg.model_dump(exclude_none=True)} for leg in legs] or [{"booking_id": group.BookingId}],
        )
        groups.append(GroupInventory(id=f"{NAME}:{group.BookingId}", vendor=NAME, sector=sector or "", airline=group.AirLineName, tickets=[ticket]))
    return groups


async def _post(client: httpx.AsyncClient, path: str, body: dict, operation: str, token: str | None = None) -> Any:
    headers = {"X-Api-Token": _secret(settings.al_ayyan_api_token), "Accept": "application/json"}
    if token:
        headers["Authorization"] = f"Bearer {token}"
    try:
        response = await client.post(f"{settings.al_ayyan_base_url.rstrip('/')}/api/AgentApi/{path}", json=body, headers=headers)
        response.raise_for_status()
        return response.json()
    except httpx.TimeoutException as exc:
        raise AlAyyanError(f"Al Ayyan {operation} timed out", error_code="upstream_timeout") from exc
    except httpx.HTTPStatusError as exc:
        raise AlAyyanError(f"Al Ayyan {operation} returned HTTP {exc.response.status_code}",
                           error_code=f"upstream_http_{exc.response.status_code}") from exc
    except (httpx.HTTPError, ValueError) as exc:
        raise AlAyyanError(f"Al Ayyan {operation} request failed") from exc


async def _access_token(client: httpx.AsyncClient, fresh: bool = False) -> str:
    global _token
    if not fresh and _token and _token[1] > time.monotonic():
        return _token[0]
    _token = None
    payload = await _post(client, "Authenticate/Login", {"username": settings.al_ayyan_username, "password": _secret(settings.al_ayyan_password)}, "login")
    token = payload.get("AccessToken") if isinstance(payload, dict) else None
    if not isinstance(token, str) or not token.strip():
        raise AlAyyanError("Al Ayyan login response did not include an access token", error_code="invalid_response")
    seconds = payload.get("ExpiresIn")
    seconds = seconds if isinstance(seconds, int) and not isinstance(seconds, bool) and seconds > 0 else 0
    _token = (token, time.monotonic() + seconds / 2)  # well before it ends
    return token


async def fetch_inventory(transport: httpx.AsyncBaseTransport | None = None) -> list[GroupInventory]:
    if not is_configured():
        raise AlAyyanError("Al Ayyan is not configured", error_code="not_configured")
    today = date.today()
    body = {"fromDate": today.isoformat(), "toDate": (today + timedelta(days=SEARCH_DAYS)).isoformat(), "flexible": True}
    timeout = httpx.Timeout(settings.vendor_timeout_seconds, connect=min(settings.vendor_timeout_seconds, 3.0))
    async with httpx.AsyncClient(timeout=timeout, transport=transport) as client:
        try:
            payload = await _post(client, "SearchGroups", body, "groups", await _access_token(client))
        except AlAyyanError as error:
            if error.error_code != "upstream_http_401":
                raise
            payload = await _post(client, "SearchGroups", body, "groups", await _access_token(client, fresh=True))
    if not isinstance(payload, dict) or not isinstance(payload.get("Results"), list):
        raise AlAyyanError("Al Ayyan groups response did not include a Results array", error_code="invalid_response")
    try:
        return normalize(payload["Results"])
    except ValidationError as exc:
        raise AlAyyanError("Al Ayyan groups did not match the expected shape", error_code="invalid_response") from exc
