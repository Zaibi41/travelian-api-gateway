"""Skypass seat holds (production API: holds are real).

Documented requests (Skypass Postman collection, docs/api/group-holds.md):
- POST /hold-available-seats  form: ticket_id, quantity, open_seats_slot
    -> {"status": "success", "bal_seats": "1", "message": "1 Ticket(s) on hold"}
- POST /release-seats          form: ticket_id, open_seats_slot
    -> {"status": "success", "message": "Ticket on hold free now."}
- GET  /ticket/{id}            -> tickets.open_adult_price (per adult), tickets.airline_pnr
The hold answer carries no hold id, expiry or price: the gateway keeps its own hold record
(expiry = creation + GROUP_HOLD_MINUTES) and takes the price from the listing.
With SKYPASS_SUBMIT_BOOKING_ENABLED the seat hold is followed by submit-booking, a booking on hold at
Skypass (booking.py). Issuing is not built.

supplier_ref: "ticket_id:slot" (seats held only; released with release-seats),
"ticket_id:slot:B<booking_id>" (booking on hold at Skypass; released with cancel-booking) or
"ticket_id:slot:?" (submit-booking sent but the booking not identified; released by hand).
Hold, submit and release change supplier state; hold and submit are never retried.
"""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from datetime import datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation
from typing import Any

import httpx

from app.core.config import settings
from app.schemas.group_ticketing import GroupTicket
from app.schemas.live_flights import HoldContact, HoldPassenger
from app.services.group_ticketing_view import GroupMoney, supplier_cost
from app.vendors.group_ticketing.skypass import booking
from app.vendors.group_ticketing.skypass.inventory import SkypassError, _authenticate

NAME = "skypass"


class SkypassRefused(Exception):
    """The supplier answered clearly that it did nothing."""


class SkypassReleaseByHand(SkypassRefused):
    """The booking can't be released through the API. final: the release is not tried again."""

    final = True

    def __init__(self, message: str, error_code: str):
        super().__init__(message)
        self.error_code = error_code


def booking_ref(seat_ref: str, booking_id: str | None) -> str:
    """The supplier_ref once submit-booking was sent; booking_id None: not identified."""
    return f"{seat_ref}:{'B' + booking_id if booking_id else '?'}"


def _split_ref(supplier_ref: str) -> tuple[str, str]:
    ticket_id, _, rest = supplier_ref.partition(":")
    slot = rest.partition(":")[0]
    if not ticket_id or not slot:
        raise SkypassError("Skypass hold reference is incomplete", error_code="invalid_reference")
    return ticket_id, slot


class SkypassHoldProvider:
    """GroupHoldProvider for Skypass. `transport` lets tests answer the HTTP calls."""

    supports_issue = False
    issue_unavailable_reason = "Issuing is not available for this provider yet"
    #: Seconds between reads of the booking list after submit-booking.
    read_delay = 1.0

    @property
    def submits_booking(self) -> bool:
        return settings.skypass_submit_booking_enabled

    def booking_check(self, passengers: list[HoldPassenger]) -> list[tuple[int, str]]:
        """What submit-booking needs from every traveler and they lack: (index, field)."""
        return booking.missing_fields(passengers)

    def __init__(self, transport: httpx.AsyncBaseTransport | None = None) -> None:
        self.base_url = (settings.skypass_endpoint or "").rstrip("/")
        self.transport = transport

    def _client(self) -> httpx.AsyncClient:
        timeout = httpx.Timeout(settings.vendor_timeout_seconds, connect=min(settings.vendor_timeout_seconds, 3.0))
        return httpx.AsyncClient(timeout=timeout, transport=self.transport)

    async def _post_form(self, client: httpx.AsyncClient, token: str, path: str, fields: dict[str, str], operation: str) -> dict[str, Any]:
        try:
            response = await client.post(f"{self.base_url}/{path}", headers={"Authorization": f"Bearer {token}", "Accept": "application/json"},
                                         files={name: (None, value) for name, value in fields.items()})
            response.raise_for_status()
            payload = response.json()
        except httpx.TimeoutException as exc:
            raise SkypassError(f"Skypass {operation} timed out", error_code="upstream_timeout") from exc
        except httpx.HTTPStatusError as exc:
            raise SkypassError(f"Skypass {operation} returned HTTP {exc.response.status_code}", error_code=f"upstream_http_{exc.response.status_code}") from exc
        except (httpx.HTTPError, ValueError) as exc:
            raise SkypassError(f"Skypass {operation} request failed") from exc
        if not isinstance(payload, dict):
            raise SkypassError(f"Skypass {operation} response must be a JSON object", error_code="invalid_response")
        return payload

    async def hold(self, ticket: GroupTicket, passengers: list[HoldPassenger], contact: HoldContact):
        from app.services.group_holds import HeldSeats  # late import: group_holds imports this module

        if not ticket.source_ticket_id or not ticket.source_slot:
            raise SkypassError("Skypass ticket has no id or open_seats_slot", error_code="invalid_ticket")
        cost = supplier_cost(ticket)
        if cost is None:
            raise SkypassError("Skypass ticket has no adult price", error_code="no_price")
        async with self._client() as client:
            token = await _authenticate(client, self.base_url)
            payload = await self._post_form(client, token, "hold-available-seats", {
                "ticket_id": ticket.source_ticket_id, "quantity": str(len(passengers)), "open_seats_slot": ticket.source_slot,
            }, "hold")
        if str(payload.get("status", "")).casefold() != "success":
            raise SkypassRefused(str(payload.get("message") or "not held"))
        return HeldSeats(pnr=(ticket.pnr or "").strip().upper() or None, supplier_ref=f"{ticket.source_ticket_id}:{ticket.source_slot}", cost_per_adult=cost)

    async def price(self, held) -> GroupMoney:
        ticket_id, _ = _split_ref(held.supplier_ref)
        async with self._client() as client:
            token = await _authenticate(client, self.base_url)
            try:
                response = await client.get(f"{self.base_url}/ticket/{ticket_id}", headers={"Authorization": f"Bearer {token}", "Accept": "application/json"})
                response.raise_for_status()
                payload = response.json()
            except httpx.HTTPError as exc:
                raise SkypassError("Skypass ticket detail request failed") from exc
        detail = payload.get("tickets") if isinstance(payload, dict) else None
        raw = detail.get("open_adult_price") if isinstance(detail, dict) else None
        try:
            amount = Decimal(str(raw).replace(",", "").strip())
        except (InvalidOperation, ValueError):
            raise SkypassError("Skypass ticket detail has no usable adult price", error_code="invalid_response") from None
        if amount <= 0:
            raise SkypassError("Skypass ticket detail has no usable adult price", error_code="invalid_response")
        return GroupMoney(amount_minor=int(amount * 100) * max(held.adults, 1), currency=settings.group_ticketing_default_currency)

    async def submit(self, ticket_id: str, passengers: list[HoldPassenger], agent: booking.Agent,
                     before_send: Callable[[], Awaitable[None]]) -> booking.Submitted:
        """Create the booking on hold at Skypass for the seats just held, and find it in the booking list.
        submit-booking is sent at most once, only after the list was read and before_send succeeded; anything raised
        means it was not sent. Its answer is not relied on."""
        async with self._client() as client:
            token = await _authenticate(client, self.base_url)
            before = {str(row.get("id")) for row in await booking.list_rows(client, self.base_url, token)}
            fields = booking.submit_fields(ticket_id, passengers, agent)
            await before_send()
            sent_at = datetime.now(timezone.utc)
            answer = await booking.post_submit(client, self.base_url, token, fields)
            found = None
            for attempt in range(3):
                if attempt:
                    await asyncio.sleep(self.read_delay)
                try:
                    rows = await booking.list_rows(client, self.base_url, token)
                except SkypassError:
                    continue
                candidates = booking.new_rows(rows, before, ticket_id, passengers, sent_at - timedelta(minutes=5))
                if candidates:
                    found = booking.identify(candidates, passengers, read_at=datetime.now(timezone.utc))
                    break
        return booking.Submitted(found, answer, sent_at)

    async def _cancel(self, booking_id: str) -> None:
        """cancel-booking with the booking_id. Refused: released only if the list shows the booking Cancelled
        (Skypass may have ended it first); otherwise it is released by hand, never tried with another id."""
        async with self._client() as client:
            token = await _authenticate(client, self.base_url)
            try:
                payload = await self._post_form(client, token, "cancel-booking", {"id": booking_id}, "cancellation")
                refused = str(payload.get("status", "")).casefold() != "success"
            except SkypassError as error:
                if error.error_code not in {f"upstream_http_{code}" for code in (400, 403, 404, 405, 409, 410, 422)}:
                    raise  # unclear: the expiry job tries again
                refused = True
            if not refused:
                return
            try:
                rows = await booking.list_rows(client, self.base_url, token)
            except SkypassError:
                rows = []
        if booking.is_cancelled(rows, booking_id):
            return
        raise SkypassReleaseByHand("Skypass refused the cancellation", "cancel_refused")

    async def release(self, held) -> None:
        ticket_id, slot = _split_ref(held.supplier_ref)
        parts = held.supplier_ref.split(":", 2)
        if len(parts) == 3:
            if not parts[2].startswith("B"):
                raise SkypassReleaseByHand("The Skypass booking was not identified", "release_manually")
            await self._cancel(parts[2][1:])
            return
        async with self._client() as client:
            token = await _authenticate(client, self.base_url)
            payload = await self._post_form(client, token, "release-seats", {"ticket_id": ticket_id, "open_seats_slot": slot}, "release")
        if str(payload.get("status", "")).casefold() != "success":
            raise SkypassRefused(str(payload.get("message") or "not released"))

    async def issue(self, held, cost_per_adult: GroupMoney) -> list[str]:
        raise SkypassError("Skypass ticket issuing is not built", error_code="not_supported")
