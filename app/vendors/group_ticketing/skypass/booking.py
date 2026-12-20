"""Skypass booking on hold (SKYPASS_SUBMIT_BOOKING_ENABLED).

Requests (Skypass Postman collection; it has no response examples):
- POST /submit-booking  multipart: ticket_id, passengers[<field>][n], agent_details[id|name|email].
- GET  /bookings        no query parameters (with booking_status/limit/page it answers 500; read-only check 20 Dec 2026)
    -> {"status", "tickets": [{id, booking_id, ticket_id, passport_number, passport_expiry, dob, passengers_type,
        on_hold_status, time_left, on_hold_rule, created_at (UTC ISO), is_api_booking, airline_pnr}]}, one row per traveler.
- POST /cancel-booking  form: id ("cancels a booking if it is on hold, otherwise error").
The submit answer is not relied on: the new booking is found in the list. Nothing here logs traveler data.
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import httpx

from app.schemas.live_flights import HoldPassenger
from app.vendors.group_ticketing.skypass.inventory import SkypassError

#: ISO 3166-1 alpha-3 -> English short name (the collection's example sends "Pakistan").
COUNTRIES: dict[str, str] = json.loads(Path(__file__).with_name("countries.json").read_text(encoding="utf-8"))
#: submit-booking may take longer than a search; a timeout here leaves the booking to be found in the list.
SUBMIT_TIMEOUT_SECONDS = 30.0


@dataclass(frozen=True)
class Agent:
    """The signed-in portal user (agent_details), read on the server."""
    id: str
    name: str
    email: str

    def __repr__(self) -> str:
        return "Agent()"


@dataclass(frozen=True)
class Found:
    """The booking as the list shows it (no traveler data)."""
    booking_id: str
    row_ids: list[str]
    on_hold_status: str | None
    time_left: list[str]           # as sent, one per traveler
    on_hold_rule: str | None
    airline_pnr: str | None
    expires_at: datetime | None    # only when every time_left reads unambiguously


@dataclass(frozen=True)
class Submitted:
    """submit-booking was sent. found None: not exactly one matching booking (unknown)."""
    found: Found | None
    answer: str                    # "http 200 success", "timeout", ... : for diagnosis only
    sent_at: datetime


def _country(passenger: HoldPassenger) -> str | None:
    return COUNTRIES.get((passenger.nationality or passenger.document_country or "").upper())


def missing_fields(passengers: list[HoldPassenger]) -> list[tuple[int, str]]:
    missing = []
    for index, passenger in enumerate(passengers):
        if passenger.id_type != "PSPT" or not passenger.document_number:
            missing.append((index, "document_number"))
        if passenger.id_type != "PSPT" or not passenger.document_expiry:
            missing.append((index, "document_expiry"))
        if not _country(passenger):
            missing.append((index, "nationality"))
    return missing


def submit_fields(ticket_id: str, passengers: list[HoldPassenger], agent: Agent) -> dict[str, str]:
    fields = {"ticket_id": ticket_id}
    for n, passenger in enumerate(passengers):
        values = {
            "passengers_type": "Infant" if passenger.type == "INF" else "Adult",
            "title": (passenger.title or "").title(),
            "sur_name": passenger.last_name or "",
            "given_name": passenger.first_name or "",
            "passport_number": passenger.document_number or "",
            "dob": passenger.date_of_birth.isoformat() if passenger.date_of_birth else "",
            "passport_expiry": passenger.document_expiry.isoformat() if passenger.document_expiry else "",
            "nationality": _country(passenger) or "",
        }
        fields.update({f"passengers[{name}][{n}]": value for name, value in values.items()})
    fields.update({"agent_details[id]": agent.id, "agent_details[name]": agent.name, "agent_details[email]": agent.email})
    return fields


async def post_submit(client: httpx.AsyncClient, base_url: str, token: str, fields: dict[str, str]) -> str:
    """Send once. Never raises: the list says what happened."""
    try:
        response = await client.post(f"{base_url}/submit-booking", headers={"Authorization": f"Bearer {token}", "Accept": "application/json"},
                                     files={name: (None, value) for name, value in fields.items()}, timeout=SUBMIT_TIMEOUT_SECONDS)
    except httpx.TimeoutException:
        return "timeout"
    except httpx.HTTPError:
        return "request failed"
    try:
        status = str(response.json().get("status", ""))[:32]
    except (ValueError, AttributeError):
        status = "unreadable"
    return f"http {response.status_code} {status}".strip()


async def list_rows(client: httpx.AsyncClient, base_url: str, token: str) -> list[dict[str, Any]]:
    try:
        response = await client.get(f"{base_url}/bookings", headers={"Authorization": f"Bearer {token}", "Accept": "application/json"})
        response.raise_for_status()
        payload = response.json()
    except (httpx.HTTPError, ValueError) as exc:
        raise SkypassError("Skypass booking list request failed") from exc
    rows = payload.get("tickets") if isinstance(payload, dict) else None
    if not isinstance(rows, list):
        raise SkypassError("Skypass booking list has no tickets array", error_code="invalid_response")
    return [row for row in rows if isinstance(row, dict)]


def _passport(value: Any) -> str:
    return re.sub(r"[^A-Z0-9]", "", str(value or "").upper())


def _created(value: Any) -> datetime | None:
    try:
        when = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except ValueError:
        return None
    return when if when.tzinfo else when.replace(tzinfo=timezone.utc)


def new_rows(rows: list[dict], before: set[str], ticket_id: str, passengers: list[HoldPassenger], since: datetime) -> list[dict]:
    """Rows that weren't in the list before the submit: this ticket, one of these passports, created after it."""
    passports = {_passport(p.document_number) for p in passengers}
    return [row for row in rows
            if row.get("id") is not None and str(row["id"]) not in before and str(row.get("ticket_id")) == ticket_id
            and _passport(row.get("passport_number")) in passports
            and (created := _created(row.get("created_at"))) is not None and created >= since]


_CLOCK = re.compile(r"(\d{1,3}):([0-5]\d):([0-5]\d)")
_UNITS = re.compile(r"(?:(\d+)\s*(?:days?|d))?[\s,]*(?:(\d+)\s*(?:hours?|hrs?|h))?[\s,]*(?:(\d+)\s*(?:minutes?|mins?|m))?"
                    r"[\s,]*(?:(?:and\s+)?(\d+)\s*(?:seconds?|secs?|s))?")


def parse_time_left(value: Any) -> timedelta | None:
    """Only forms that can mean one thing: HH:MM:SS, or numbers with their units ("1h 30m", "45 minutes"), from one
    minute to three days. A bare number or "MM:SS"-like text is not guessed."""
    if not isinstance(value, str):
        return None
    text = value.strip().lower()
    if clock := _CLOCK.fullmatch(text):
        hours, minutes, seconds = (int(part) for part in clock.groups())
        left = timedelta(hours=hours, minutes=minutes, seconds=seconds)
    elif (units := _UNITS.fullmatch(text)) and any(units.groups()):
        days, hours, minutes, seconds = (int(part or 0) for part in units.groups())
        left = timedelta(days=days, hours=hours, minutes=minutes, seconds=seconds)
    else:
        return None
    return left if timedelta(minutes=1) <= left <= timedelta(days=3) else None


def identify(rows: list[dict], passengers: list[HoldPassenger], *, read_at: datetime) -> Found | None:
    """Exactly one booking with exactly one row per traveler, not cancelled; otherwise None (unknown)."""
    booking_ids = {str(row.get("booking_id") or "").strip() for row in rows}
    if len(booking_ids) != 1 or not (booking_id := booking_ids.pop()) or ":" in booking_id:
        return None
    if sorted(_passport(row.get("passport_number")) for row in rows) != sorted(_passport(p.document_number) for p in passengers):
        return None
    if any(str(row.get("on_hold_status", "")).strip().casefold() == "cancelled" for row in rows):
        return None
    left = [parse_time_left(row.get("time_left")) for row in rows]
    first = rows[0]
    text = lambda value: None if value is None else str(value)[:64]  # noqa: E731
    return Found(booking_id=booking_id, row_ids=[str(row["id"]) for row in rows], on_hold_status=text(first.get("on_hold_status")),
                 time_left=[str(row.get("time_left"))[:64] for row in rows], on_hold_rule=text(first.get("on_hold_rule")),
                 airline_pnr=text(first.get("airline_pnr")),
                 expires_at=read_at + min(left) if all(value is not None for value in left) else None)


def is_cancelled(rows: list[dict], booking_id: str) -> bool:
    mine = [row for row in rows if str(row.get("booking_id")) == booking_id]
    return bool(mine) and all(str(row.get("on_hold_status", "")).strip().casefold() == "cancelled" for row in mine)
