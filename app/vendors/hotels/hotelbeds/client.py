"""Hotelbeds (APItude) HTTP client: Hotel Booking API 1.0 and Hotel Content API 1.0.

- Every call carries `Api-key` and `X-Signature` = SHA-256 (hex) of api key + secret + the current Unix time in
  seconds, worked out per call. Accept JSON, gzip (Hotelbeds checks gzip use at certification).
- Booking API under {endpoint}/hotel-api/1.0, Content API under {endpoint}/hotel-content-api/1.0. The host (test or live)
  comes from HOTELBEDS_ENDPOINT only.
- Errors answer {"error": {"code", "message"}}: logged by operation, code and HTTP status only. Credentials are never
  logged or returned.
- Booking and cancelling change supplier state: sent only with HOTELBEDS_WRITE_ENABLED, never retried. Booking waits at
  least 60 seconds (Hotelbeds' certification rule); a timeout means the outcome is unknown and must be checked.
"""

from __future__ import annotations

import hashlib
import logging
import time
from typing import Any

import httpx
from pydantic import SecretStr

from app.core.config import settings

logger = logging.getLogger(__name__)

NAME = "hotelbeds"
BOOKING = "/hotel-api/1.0"
CONTENT = "/hotel-content-api/1.0"


class HotelbedsError(RuntimeError):
    """Supplier call failed. `public_message` is safe to show; `error_code` is Hotelbeds' own code or ours."""

    def __init__(self, error_code: str, public_message: str = "The hotel supplier request failed.", *, status: int | None = None):
        super().__init__(error_code)
        self.error_code = error_code
        self.public_message = public_message
        self.status = status


class HotelbedsNotConfigured(HotelbedsError):
    def __init__(self):
        super().__init__("not_configured", "The hotel supplier is not configured.")


class HotelbedsWritesDisabled(HotelbedsError):
    def __init__(self):
        super().__init__("writes_disabled", "Calls that change bookings at the hotel supplier are turned off.")


def signature(api_key: str, secret: str, now: float | None = None) -> str:
    return hashlib.sha256(f"{api_key}{secret}{int(now if now is not None else time.time())}".encode()).hexdigest()


class HotelbedsClient:
    def __init__(self, base_url: str | None, api_key: SecretStr | None, secret: SecretStr | None, *, timeout_seconds: float = 30.0,
                 booking_timeout_seconds: float = 60.0, writes_enabled: bool = False, transport: httpx.AsyncBaseTransport | None = None):
        if not base_url or api_key is None or secret is None or not api_key.get_secret_value() or not secret.get_secret_value():
            raise HotelbedsNotConfigured()
        self.base_url = base_url.rstrip("/")
        self._key = api_key.get_secret_value()
        self._secret = secret.get_secret_value()
        self.timeout = httpx.Timeout(timeout_seconds, connect=min(timeout_seconds, 5.0))
        self.booking_timeout = httpx.Timeout(max(booking_timeout_seconds, 60.0), connect=5.0)
        self.writes_enabled = writes_enabled
        self.transport = transport

    def _headers(self) -> dict[str, str]:
        return {"Api-key": self._key, "X-Signature": signature(self._key, self._secret), "Accept": "application/json",
                "Accept-Encoding": "gzip"}

    async def request(self, operation: str, method: str, path: str, *, params: dict | None = None, body: dict | None = None,
                      writes: bool = False, timeout: httpx.Timeout | None = None) -> Any:
        """One call; returns the JSON answer. `operation` is a label for logs."""
        if writes and not self.writes_enabled:
            raise HotelbedsWritesDisabled()
        kwargs: dict[str, Any] = {"headers": self._headers()}
        if params:
            kwargs["params"] = {key: value for key, value in params.items() if value is not None}
        if body is not None:
            kwargs["json"] = body
        try:
            async with httpx.AsyncClient(timeout=timeout or self.timeout, transport=self.transport) as client:
                response = await client.request(method, f"{self.base_url}{path}", **kwargs)
        except httpx.TimeoutException:
            logger.warning("Hotelbeds call timed out", extra={"operation": operation})
            raise HotelbedsError("timeout", "The hotel supplier did not respond in time.") from None
        except httpx.HTTPError as error:
            logger.warning("Hotelbeds call failed", extra={"operation": operation, "exception_type": type(error).__name__})
            raise HotelbedsError("upstream_error", "The hotel supplier can't be reached.") from None
        try:
            data = response.json()
        except ValueError:
            data = None
        if response.status_code >= 400:
            raise self._http_error(operation, response.status_code, data)
        if not isinstance(data, dict):
            logger.warning("Hotelbeds answer was not JSON", extra={"operation": operation, "supplier_status": response.status_code})
            raise HotelbedsError("invalid_response", "The hotel supplier returned an unusable response.", status=response.status_code)
        if isinstance(data.get("error"), dict):  # an error in a 200 answer
            raise self._http_error(operation, response.status_code, data)
        return data

    @staticmethod
    def _http_error(operation: str, status: int, body: Any) -> HotelbedsError:
        error = body.get("error") if isinstance(body, dict) else None
        code = str(error.get("code")) if isinstance(error, dict) and error.get("code") else f"http_{status}"
        logger.warning("Hotelbeds answered with an error", extra={"operation": operation, "supplier_status": status, "error_code": code})
        if status in (401, 403):
            # 403 is also the evaluation key's daily quota (50 requests).
            return HotelbedsError(code, "The hotel supplier refused the gateway's credentials or its request limit was reached.", status=status)
        if status == 429:
            return HotelbedsError("rate_limited", "The hotel supplier's request limit was reached. Try again in a minute.", status=status)
        return HotelbedsError(code, "The hotel supplier could not complete the request.", status=status)

    # ---------- Booking API ----------

    async def status(self) -> dict:
        return await self.request("status", "GET", f"{BOOKING}/status")

    async def availability(self, payload: dict) -> dict:
        return await self.request("availability", "POST", f"{BOOKING}/hotels", body=payload)

    async def check_rates(self, rate_keys: list[str], language: str) -> dict:
        return await self.request("checkrates", "POST", f"{BOOKING}/checkrates",
                                  body={"language": language, "rooms": [{"rateKey": key} for key in rate_keys]})

    async def book(self, payload: dict) -> dict:
        return await self.request("booking", "POST", f"{BOOKING}/bookings", body=payload, writes=True, timeout=self.booking_timeout)

    async def booking_detail(self, reference: str, language: str) -> dict:
        return await self.request("booking_detail", "GET", f"{BOOKING}/bookings/{reference}", params={"language": language})

    async def booking_list(self, *, start: str, end: str, filter_type: str = "CREATION", first: int = 1, last: int = 100,
                           client_reference: str | None = None) -> dict:
        return await self.request("booking_list", "GET", f"{BOOKING}/bookings", params={
            "start": start, "end": end, "filterType": filter_type, "from": first, "to": last, "clientReference": client_reference})

    async def cancel(self, reference: str, *, simulate: bool, language: str) -> dict:
        return await self.request("cancel_simulation" if simulate else "cancel", "DELETE", f"{BOOKING}/bookings/{reference}",
                                  params={"cancellationFlag": "SIMULATION" if simulate else "CANCELLATION", "language": language},
                                  writes=not simulate, timeout=self.booking_timeout)

    # ---------- Content API ----------

    async def destinations(self, *, language: str, first: int, last: int) -> dict:
        return await self.request("content_destinations", "GET", f"{CONTENT}/locations/destinations", params={
            "fields": "code,name,countryCode", "language": language, "from": first, "to": last, "useSecondaryLanguage": "false"})

    async def destination_hotels(self, destination_code: str, language: str, first: int, last: int, fields: str) -> dict:
        return await self.request("content_destination_hotels", "GET", f"{CONTENT}/hotels", params={
            "destinationCode": destination_code, "fields": fields, "language": language, "from": first, "to": last,
            "useSecondaryLanguage": "false"})

    async def hotels(self, codes: list[int], language: str) -> dict:
        return await self.request("content_hotels", "GET", f"{CONTENT}/hotels", params={
            "codes": ",".join(str(code) for code in codes),
            "fields": "code,name,countryCode,destinationCode,city,address,postalCode,categoryCode,phones,images",
            "language": language, "from": 1, "to": len(codes), "useSecondaryLanguage": "false"})

    async def rate_comment(self, code: str, date: str, language: str) -> dict:
        return await self.request("content_ratecomment", "GET", f"{CONTENT}/types/ratecommentdetails", params={
            "code": code, "date": date, "language": language, "useSecondaryLanguage": "false"})


def configured() -> bool:
    return bool(settings.hotelbeds_endpoint and settings.hotelbeds_api_key and settings.hotelbeds_secret)


def configured_client() -> HotelbedsClient:
    return HotelbedsClient(
        settings.hotelbeds_endpoint, settings.hotelbeds_api_key, settings.hotelbeds_secret,
        timeout_seconds=settings.hotelbeds_timeout_seconds, booking_timeout_seconds=settings.hotelbeds_booking_timeout_seconds,
        writes_enabled=settings.hotelbeds_write_enabled,
    )
