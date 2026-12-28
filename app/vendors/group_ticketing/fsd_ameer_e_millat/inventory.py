"""FSD Ameer-e-Millat group inventory (read-only) and the supplier client.

Contract: the supplier's Postman collection, given by the owner (December 2026). Nothing here was verified live: no base URL or
credentials were available when this was written (docs/api/fsd-ameer-e-millat.md lists what is unknown).

- POST /api/login, form fields `email` and `password` (the collection sends them as form-data; its written text says `username`,
  see LOGIN_EMAIL_FIELD) -> {"token": "..."}; wrong login: HTTP 422 {"message": "Password mismatch"}; a call without a valid
  token: HTTP 401 {"error": "Unauthenticated."}. The token is sent as `Authorization: Bearer ...`.
- GET /api/available/airlines -> {"airlines": [{id, airline_name, short_name, logo_url}]}.
- GET /api/available/groups?type&airline_id&sector&dept_date (all four optional) -> {"groups": [{id, airline_id, dept_date,
  arv_date, sector, type, price ("103000", PKR), baggage ("50+7"), meal ("YES"), pnr, entry_date, details: [{id, group_id, sr,
  flight_no ("ER 807"), flight_date, origin, destination, seats ("10"), dept_time ("10:10:00"), arv_time}]}]}.
- GET /api/available/seats/{id} -> {"seats": 27} (live_seats).
Credentials and tokens are never logged or returned.
"""

from __future__ import annotations

import json
import logging
import re
import time
from datetime import datetime
from functools import lru_cache
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

import httpx
from pydantic import BaseModel, ConfigDict, Field, ValidationError

from app.core.config import settings
from app.schemas.group_ticketing import GroupInventory, GroupLeg, GroupTicket
from app.vendors.group_ticketing.legs import mark_return
from app.vendors.group_ticketing.skypass.inventory import split_baggage

logger = logging.getLogger(__name__)

NAME = "fsd_ameer_e_millat"
#: The city of every airport code (the file the itinerary PDF uses), read the other way round here.
AIRPORT_CITIES = Path(__file__).resolve().parents[3] / "data" / "airport_cities.json"
#: The supplier's own misspellings, and cities that the file lists for more than one airport (or spells another way).
CITY_AIRPORTS = {"RIAYDH": "RUH", "DUBAI": "DXB", "DOHA": "DOH", "ABU DHABI": "AUH", "MADINAH": "MED", "MADINA": "MED", "MEDINA": "MED"}
#: The login form's field for the account's email. The collection's request sends `email`; its written description says
#: `username`. If the supplier rejects `email`, change this one constant.
LOGIN_EMAIL_FIELD = "email"
#: The supplier's dates and times are taken to be Pakistan time (not stated by the supplier).
SUPPLIER_TIME_ZONE = ZoneInfo("Asia/Karachi")
#: The airline list changes rarely and the supplier rate-limits (60 a minute): it is kept this long.
AIRLINES_SECONDS = 3600.0

_token: str | None = None
_airlines: tuple[float, dict[str, str]] | None = None  # (when to read it again: time.monotonic(), airline id -> name)


class FsdError(RuntimeError):
    def __init__(self, message: str, *, error_code: str = "upstream_error") -> None:
        super().__init__(message)
        self.error_code = error_code
        self.public_message = "Supplier request failed."


class FsdDetail(BaseModel):
    model_config = ConfigDict(extra="ignore")

    sr: str | int | None = None
    flight_no: str | None = None
    flight_date: str | None = None
    origin: str | None = None
    destination: str | None = None
    seats: str | int | None = None
    dept_time: str | None = None
    arv_time: str | None = None


class FsdGroup(BaseModel):
    model_config = ConfigDict(extra="ignore")

    id: int | str
    airline_id: str | int | None = None
    dept_date: str | None = None
    arv_date: str | None = None
    sector: str | None = None
    type: str | None = None
    price: str | int | float | None = None
    baggage: str | None = None
    meal: str | None = None
    pnr: str | None = None
    details: list[FsdDetail] = Field(default_factory=list)


def _secret(value) -> str:
    return value.get_secret_value() if value else ""


def is_configured() -> bool:
    """Off unless FSD_AMEER_E_MILLAT_ENABLED and the address and login are all set (then it does not exist for the gateway)."""
    has_login = bool(settings.fsd_ameer_e_millat_email and _secret(settings.fsd_ameer_e_millat_password))
    return bool(settings.fsd_ameer_e_millat_enabled and settings.fsd_ameer_e_millat_base_url
                and (_secret(settings.fsd_ameer_e_millat_token) or has_login))


def _day(value: str | None) -> str | None:
    return value[:10] if value and len(value) >= 10 else None


def _clock(value: str | None) -> str | None:
    return value[:5] if value and len(value) >= 5 and value[2] == ":" else None


@lru_cache(maxsize=1)
def _codes_by_city() -> tuple[frozenset[str], dict[str, str]]:
    """All airport codes, and city name -> code for the names that only one airport has."""
    cities = json.loads(AIRPORT_CITIES.read_text(encoding="utf-8"))
    found: dict[str, list[str]] = {}
    for code, city in cities.items():
        found.setdefault(city.upper(), []).append(code)
    return frozenset(cities), {city: codes[0] for city, codes in found.items() if len(codes) == 1}


def _airport(value: str | None, unknown: set[str]) -> str | None:
    """The supplier sends city names ("LAHORE"); routes are filtered by airport code ("LHE"). A code is kept, and so is
    a name with no certain airport (it is noted in `unknown`, never guessed)."""
    name = " ".join((value or "").split()).upper()
    if not name:
        return None
    codes, by_city = _codes_by_city()
    if code := CITY_AIRPORTS.get(name) or by_city.get(name):
        return code
    if name not in codes:
        unknown.add(name)
    return name


def _flight_number(value: str | None) -> str | None:
    return (value or "").replace("-", "").replace(" ", "").upper() or None


def _seats(value: Any) -> int | None:
    try:
        return int(str(value).strip())
    except (TypeError, ValueError):
        return None


_NUMBER_PREFIX = re.compile(r"^\s*\d+\s*[.)]\s*")
_ROUTE_SUFFIX = re.compile(r"\s+[A-Z]{3}(?:-[A-Z]{3})+\s*$")


def airline_label(name: str | None) -> str | None:
    """'10. SERENE AIR ISB-RUH' -> 'SERENE AIR': the supplier's own list numbering and route are not the airline's name."""
    cleaned = _ROUTE_SUFFIX.sub("", _NUMBER_PREFIX.sub("", name or "")).strip()
    return cleaned or None


def _now() -> datetime:
    return datetime.now(SUPPLIER_TIME_ZONE)


def _departed(group: FsdGroup, details: list[FsdDetail], now: datetime) -> bool:
    """True once the first flight has left. A group with no readable date is kept."""
    first = details[0] if details else None
    day = _day(first.flight_date if first else None) or _day(group.dept_date)
    clock = _clock(first.dept_time if first else None)
    if not day:
        return False
    try:
        return datetime.strptime(f"{day} {clock or '23:59'}", "%Y-%m-%d %H:%M").replace(tzinfo=SUPPLIER_TIME_ZONE) <= now
    except ValueError:
        return False


def normalize(rows: list[dict[str, Any]], airlines: dict[str, str] | None = None) -> list[GroupInventory]:
    now, airlines = _now(), airlines or {}
    groups, unknown = [], set()
    for row in rows:
        group = FsdGroup.model_validate(row)
        details = sorted(group.details, key=lambda detail: _seats(detail.sr) or 0)
        if _departed(group, details, now):
            continue
        checked, hand = split_baggage(group.baggage)
        legs = [GroupLeg(
            direction="outbound", flight_number=_flight_number(detail.flight_no), origin=_airport(detail.origin, unknown), destination=_airport(detail.destination, unknown),
            departure_date=_day(detail.flight_date), departure_time=_clock(detail.dept_time), arrival_time=_clock(detail.arv_time),
            baggage=checked, hand_carry=hand, meal=group.meal,
        ) for detail in details]
        # The supplier does not say which flights are the return. Only a plain A-B, B-A pair is marked as one.
        closed = len(legs) == 2 and legs[0].origin and legs[1].destination == legs[0].origin and legs[1].origin == legs[0].destination
        legs = mark_return(legs, legs[0].destination if closed else None)
        outbound = [leg for leg in legs if leg.direction == "outbound"]
        origin, destination = (outbound[0].origin, outbound[-1].destination) if outbound else (None, None)
        sector = f"{origin} - {destination}" if origin and destination else None
        remaining = min((seats for seats in (_seats(detail.seats) for detail in details) if seats is not None), default=None)
        name = airline_label(airlines.get(str(group.airline_id))) if group.airline_id is not None else None
        ticket = GroupTicket(
            vendor=NAME, pnr=(group.pnr or "").strip() or None, departure_date=_day(group.dept_date) or (legs[0].departure_date if legs else None),
            sector=sector, airline=name, price=group.price, remaining=remaining, meal=group.meal, baggage=checked, hand_carry=hand, legs=legs,
            supplier_group_id=str(group.id),
            subparts=[{"group_id": str(group.id), **leg.model_dump(exclude_none=True)} for leg in legs] or [{"group_id": str(group.id)}],
        )
        groups.append(GroupInventory(id=f"{NAME}:{group.id}", vendor=NAME, sector=sector or "", airline=name, tickets=[ticket]))
    if unknown:
        logger.warning("FSD Ameer-e-Millat city names with no airport code: %s", ", ".join(sorted(unknown)))
    return groups


def _timeout() -> httpx.Timeout:
    return httpx.Timeout(settings.vendor_timeout_seconds, connect=min(settings.vendor_timeout_seconds, 3.0))


async def _send(client: httpx.AsyncClient, method: str, path: str, operation: str, *, token: str | None = None, **kwargs) -> Any:
    headers = {"Accept": "application/json"}
    if token:
        headers["Authorization"] = f"Bearer {token}"
    try:
        response = await client.request(method, f"{settings.fsd_ameer_e_millat_base_url.rstrip('/')}/api/{path}", headers=headers, **kwargs)
        response.raise_for_status()
        return response.json()
    except httpx.TimeoutException as exc:
        raise FsdError(f"FSD Ameer-e-Millat {operation} timed out", error_code="upstream_timeout") from exc
    except httpx.HTTPStatusError as exc:
        raise FsdError(f"FSD Ameer-e-Millat {operation} returned HTTP {exc.response.status_code}",
                       error_code=f"upstream_http_{exc.response.status_code}") from exc
    except (httpx.HTTPError, ValueError) as exc:
        raise FsdError(f"FSD Ameer-e-Millat {operation} request failed") from exc


def configured_token() -> str:
    """The year-long token set in the settings ('' when none). The supplier refuses a second login while it is valid."""
    return _secret(settings.fsd_ameer_e_millat_token).strip()


async def login(client: httpx.AsyncClient) -> str:
    """The token to use: the one set in the settings, else a new login (kept until the supplier answers 401)."""
    global _token
    if configured_token():
        return configured_token()
    payload = await _send(client, "POST", "login", "login", data={LOGIN_EMAIL_FIELD: settings.fsd_ameer_e_millat_email,
                                                                   "password": _secret(settings.fsd_ameer_e_millat_password)})
    token = payload.get("token") if isinstance(payload, dict) else None
    if not isinstance(token, str) or not token.strip():
        raise FsdError("FSD Ameer-e-Millat login response did not include a token", error_code="invalid_response")
    _token = token
    return token


async def get(client: httpx.AsyncClient, path: str, operation: str, params: dict | None = None) -> Any:
    """An authenticated GET. A 401 (token ended) logs in again and asks once more; reads are safe to repeat."""
    token = configured_token() or _token or await login(client)
    try:
        return await _send(client, "GET", path, operation, token=token, params=params)
    except FsdError as error:
        if error.error_code != "upstream_http_401":
            raise
        if configured_token():  # the set token has ended: a login would be refused, so say what to do
            raise FsdError("FSD Ameer-e-Millat token has expired: ask the supplier for a new one and set FSD_AMEER_E_MILLAT_TOKEN",
                           error_code="token_expired") from error
    return await _send(client, "GET", path, operation, token=await login(client), params=params)


async def fetch_airlines(client: httpx.AsyncClient) -> dict[str, str]:
    global _airlines
    if _airlines and _airlines[0] > time.monotonic():
        return _airlines[1]
    payload = await get(client, "available/airlines", "airlines")
    rows = payload.get("airlines") if isinstance(payload, dict) else None
    if not isinstance(rows, list):
        raise FsdError("FSD Ameer-e-Millat airlines response did not include an airlines array", error_code="invalid_response")
    names = {str(row["id"]): str(row.get("airline_name") or "") for row in rows if isinstance(row, dict) and row.get("id") is not None}
    _airlines = (time.monotonic() + AIRLINES_SECONDS, names)
    return names


async def live_seats(group_id: str, transport: httpx.AsyncBaseTransport | None = None) -> int | None:
    """GET /api/available/seats/{id}: the seats the supplier shows for a group now (None when the answer has no number)."""
    async with httpx.AsyncClient(timeout=_timeout(), transport=transport) as client:
        payload = await get(client, f"available/seats/{group_id}", "seats")
    return _seats(payload.get("seats")) if isinstance(payload, dict) else None


async def fetch_inventory(transport: httpx.AsyncBaseTransport | None = None) -> list[GroupInventory]:
    if not is_configured():
        raise FsdError("FSD Ameer-e-Millat is not configured", error_code="not_configured")
    async with httpx.AsyncClient(timeout=_timeout(), transport=transport) as client:
        airlines = await fetch_airlines(client)
        # All four filters are optional in the supplier's description; none is sent, so every group is asked for.
        payload = await get(client, "available/groups", "groups", {"type": "", "airline_id": "", "sector": "", "dept_date": ""})
    if not isinstance(payload, dict) or not isinstance(payload.get("groups"), list):
        raise FsdError("FSD Ameer-e-Millat groups response did not include a groups array", error_code="invalid_response")
    try:
        return normalize(payload["groups"], airlines)
    except ValidationError as exc:
        raise FsdError("FSD Ameer-e-Millat groups did not match the expected shape", error_code="invalid_response") from exc
