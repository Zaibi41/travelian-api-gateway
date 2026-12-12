"""Hitit Crane NDC 20.1 (PIA): SOAP over HTTPS.

Contract (Hitit, 28 Nov 2026: "UPDATED HITIT_CRANENDC_MANUAL_20.1 (2024-10-21).pdf", the PIA NDC 20.1 samples and the
service's WSDL at {HITIT_BASE_URL}?wsdl):
- One endpoint; the operation is the SOAPAction header, `cranendc/<operation>` (doAirShopping, doOfferPrice, ...).
- "Username and password information will be defined on HTTP HEADERS field": headers `username` and `password`
  (verified against the UAT on 8 Dec 2026: doAirShopping answered with offers).
- Every request carries a Party block naming the agency (HITIT_AGENCY_ID, else the username).
- Prices come in the requested currency (PKR) with two decimals.
Credentials come from settings (.env / SSM), never code, and are never logged.
"""

from __future__ import annotations

import logging
import xml.etree.ElementTree as ET  # nosec: tree building only; parsing is parse(), which refuses any DTD
from xml.parsers import expat as pyexpat

import httpx
from pydantic import SecretStr

from app.core.config import settings

logger = logging.getLogger(__name__)

NAME = "hitit"
SOAP_NS = "http://schemas.xmlsoap.org/soap/envelope/"


class HititError(RuntimeError):
    """A Hitit call failed. `public_message` is safe to show; the rest is not."""

    def __init__(self, error_code: str, public_message: str = "The flight supplier request failed.", *, status: int | None = None):
        super().__init__(error_code)
        self.error_code = error_code
        self.public_message = public_message
        self.status = status


class HititNotConfigured(HititError):
    def __init__(self):
        super().__init__("not_configured", "This flight supplier isn't connected.")


def configured() -> bool:
    password = settings.hitit_password
    return bool(settings.hitit_base_url and settings.hitit_username and password and password.get_secret_value())


def agency_id() -> str:
    return settings.hitit_agency_id or settings.hitit_username or ""


def local(tag: str) -> str:
    """An element's name without its namespace."""
    return tag.rsplit("}", 1)[-1]


def errors(root: ET.Element) -> list[str]:
    """NDC <Error> codes in an answer (an answer can carry errors and no offers)."""
    found = []
    for element in root.iter():
        if local(element.tag) == "Error":
            code = next((child.text for child in element if local(child.tag) in ("Code", "TypeCode") and child.text), None)
            found.append((code or "error").strip())
    return found


class HititClient:
    def __init__(self, base_url: str | None = None, username: str | None = None, password: SecretStr | None = None,
                 timeout_seconds: float | None = None, transport: httpx.AsyncBaseTransport | None = None):
        base_url = base_url if base_url is not None else settings.hitit_base_url
        username = username if username is not None else settings.hitit_username
        password = password if password is not None else settings.hitit_password
        if not base_url or not username or password is None or not password.get_secret_value():
            raise HititNotConfigured()
        self.base_url = base_url
        self._username = username
        self._password = password
        seconds = timeout_seconds if timeout_seconds is not None else settings.hitit_timeout_seconds
        self.timeout = httpx.Timeout(seconds, connect=min(seconds, 5.0))
        self.transport = transport

    async def call(self, operation: str, envelope: bytes) -> ET.Element:
        """POST one SOAP envelope; the answer's first Body element. Raises HititError on any failure. Never retried here:
        a booking call that timed out may still have been made at the airline."""
        headers = {"content-type": "text/xml; charset=utf-8", "soapaction": f"cranendc/{operation}",
                   "username": self._username, "password": self._password.get_secret_value()}
        try:
            async with httpx.AsyncClient(timeout=self.timeout, transport=self.transport) as client:
                response = await client.post(self.base_url, content=envelope, headers=headers)
        except httpx.TimeoutException:
            logger.warning("Hitit call timed out", extra={"operation": operation})
            raise HititError("timeout", "The flight supplier did not respond in time.") from None
        except httpx.HTTPError as error:
            logger.warning("Hitit call failed", extra={"operation": operation, "exception_type": type(error).__name__})
            raise HititError("upstream_error", "The flight supplier can't be reached.") from None
        if response.status_code in (401, 403):
            logger.warning("Hitit refused the call", extra={"operation": operation, "status": response.status_code})
            raise HititError("unauthorized", "The flight supplier refused the gateway's credentials.", status=response.status_code)
        body = _body(response.content)
        if body is None:
            logger.warning("Hitit answer unreadable", extra={"operation": operation, "status": response.status_code})
            raise HititError(f"{operation}_failed", "The flight supplier's answer couldn't be read.", status=response.status_code)
        if local(body.tag) == "Fault":
            code = next((child.text for child in body if local(child.tag) == "faultcode"), None)
            logger.warning("Hitit returned a SOAP fault", extra={"operation": operation, "fault_code": code, "status": response.status_code})
            raise HititError(f"{operation}_failed", "The flight supplier couldn't complete the request.", status=response.status_code)
        return body

    async def air_shopping(self, envelope: bytes) -> ET.Element:
        return await self.call("doAirShopping", envelope)


#: Answers bigger than this are refused unread (a one-way family search is ~100 KB).
MAX_ANSWER_BYTES = 20 * 1024 * 1024


class _NoDtd(ValueError):
    pass


def _refuse(*_args) -> None:
    raise _NoDtd()


def _name(raw: str) -> str:
    """expat's "uri}local" (namespace_separator "}") -> ElementTree's "{uri}local"."""
    return "{" + raw if "}" in raw else raw


def parse(content: bytes) -> ET.Element:
    """An ElementTree built on expat with DTDs refused by the parser itself, whatever the document's encoding: any
    DOCTYPE, entity declaration or external entity reference stops parsing (no XXE, no entity expansion)."""
    builder = ET.TreeBuilder()
    expat = pyexpat.ParserCreate(namespace_separator="}")
    expat.StartElementHandler = lambda tag, attrs: builder.start(_name(tag), {_name(k): v for k, v in attrs.items()})
    expat.EndElementHandler = lambda tag: builder.end(_name(tag))
    expat.CharacterDataHandler = builder.data
    expat.StartDoctypeDeclHandler = _refuse
    expat.EntityDeclHandler = _refuse
    expat.UnparsedEntityDeclHandler = _refuse
    expat.ExternalEntityRefHandler = _refuse
    expat.Parse(content, True)
    return builder.close()


def _body(content: bytes) -> ET.Element | None:
    if not content or len(content) > MAX_ANSWER_BYTES:
        return None
    try:
        root = parse(content)
    except (pyexpat.ExpatError, _NoDtd, ValueError):
        return None
    body = next((child for child in root if local(child.tag) == "Body"), None)
    return next(iter(body), None) if body is not None else None


def configured_client(transport: httpx.AsyncBaseTransport | None = None) -> HititClient:
    return HititClient(transport=transport)
