"""Hotelbeds in hotel search: destination lookup, availability and hotel content (spec v3.0 Search > Hotels).

- Destinations: Hotelbeds has its own destination codes. The full list comes from the Content API (1000 a page), kept in
  memory for DESTINATIONS_TTL and matched by the destination name the search resolved ("Dubai" -> DXB), country first.
- Hotels of a destination: the Content API's hotels by destinationCode (1000 a page, with name, address, photos, phone),
  kept DESTINATION_HOTELS_TTL. Hotelbeds asks partners to keep content on their side, not ask on every search.
- Availability (Booking API 1.0 OpenAPI: no destination field) asks for those hotel codes, up to 2000 a call (Hotelbeds'
  limit), one occupancy (all rooms alike: the search form spreads adults evenly and puts children in room 1, so rooms with
  different guests are left to the other suppliers). Up to MAX_HOTELS priced hotels are kept.
- Rate comments (shown before booking, a Hotelbeds certification rule) from the check rate answer, or the Content API's
  rate comment details for rates that need no check.
"""

from __future__ import annotations

import asyncio
import logging
import time
from dataclasses import dataclass
from datetime import date

from app.core.config import settings
from app.schemas.hotels import HotelSearchRequest
from app.vendors.hotels.hotelbeds import normalize
from app.vendors.hotels.hotelbeds.client import HotelbedsClient, HotelbedsError

logger = logging.getLogger(__name__)

MAX_HOTELS = 300
DESTINATIONS_PAGE = 1000
DESTINATIONS_MAX_PAGES = 20
DESTINATIONS_TTL_SECONDS = 7 * 24 * 3600
CONTENT_BATCH = 100
CONTENT_PAGE = 1000  # the Content API's most per page
DESTINATION_HOTELS_MAX_PAGES = 3
AVAILABILITY_CODES = 2000  # Hotelbeds' most hotel codes per availability call
DESTINATION_HOTELS_TTL_SECONDS = 7 * 24 * 3600
CONTENT_TTL_SECONDS = 7 * 24 * 3600
MAX_CONTENT_CACHE = 20_000

_destinations: tuple[float, list[dict]] | None = None
_destinations_lock = asyncio.Lock()
_content: dict[int, tuple[float, normalize.HotelDetails]] = {}
_destination_hotels: dict[str, tuple[float, list[int]]] = {}
_destination_locks: dict[str, asyncio.Lock] = {}


def forget() -> None:
    """Tests: drop the caches."""
    global _destinations
    _destinations = None
    _content.clear()
    _destination_hotels.clear()


async def destination_list(client: HotelbedsClient) -> list[dict]:
    global _destinations
    if _destinations and time.time() - _destinations[0] < DESTINATIONS_TTL_SECONDS:
        return _destinations[1]
    async with _destinations_lock:
        if _destinations and time.time() - _destinations[0] < DESTINATIONS_TTL_SECONDS:
            return _destinations[1]
        found: list[dict] = []
        for page in range(DESTINATIONS_MAX_PAGES):
            first = page * DESTINATIONS_PAGE + 1
            data = await client.destinations(language=settings.hotelbeds_language, first=first, last=first + DESTINATIONS_PAGE - 1)
            items = normalize.destinations(data)
            found.extend(items)
            total = data.get("total") if isinstance(data.get("total"), int) else None
            if not items or (total is not None and first + DESTINATIONS_PAGE - 1 >= total):
                break
        _destinations = (time.time(), found)
        logger.info("Hotelbeds destinations loaded", extra={"count": len(found)})
        return found


def _key(text: str) -> str:
    return " ".join("".join(ch if ch.isalnum() else " " for ch in text.lower()).split())


def match_destination(items: list[dict], name: str, country_code: str | None = None) -> dict | None:
    """Exact name first, then a name that starts with the text (shortest), then the text's first word; the same country
    wins a tie. "Dubai, United Arab Emirates" -> "Dubai"."""
    wanted = _key(name.split(",")[0])
    if not wanted:
        return None
    country = (country_code or "").upper()

    def best(candidates: list[dict]) -> dict | None:
        if not candidates:
            return None
        return sorted(candidates, key=lambda d: ((d.get("country_code") or "").upper() != country if country else False, len(d["name"])))[0]

    exact = best([d for d in items if _key(d["name"]) == wanted])
    if exact:
        return exact
    starts = best([d for d in items if _key(d["name"]).startswith(wanted)])
    if starts:
        return starts
    return best([d for d in items if _key(d["name"]).split(" ")[:1] == wanted.split(" ")[:1]]) if len(wanted) >= 4 else None


def suggest(items: list[dict], query: str, limit: int = 20) -> list[dict]:
    wanted = _key(query)
    if len(wanted) < 2:
        return []
    starts = [d for d in items if _key(d["name"]).startswith(wanted)]
    inside = [d for d in items if wanted in _key(d["name"]) and d not in starts]
    return (sorted(starts, key=lambda d: len(d["name"])) + sorted(inside, key=lambda d: len(d["name"])))[:limit]


def one_occupancy(request: HotelSearchRequest) -> dict | None:
    """The single occupancy for all rooms, or None when the rooms differ."""
    first = request.rooms[0]
    if any(room.adults != first.adults or sorted(room.children_ages) != sorted(first.children_ages) for room in request.rooms):
        return None
    rooms = len(request.rooms)
    occupancy = {"rooms": rooms, "adults": first.adults * rooms, "children": len(first.children_ages) * rooms}
    if first.children_ages:
        occupancy["paxes"] = [{"type": "CH", "age": age} for _ in range(rooms) for age in first.children_ages]
    return occupancy


CONTENT_FIELDS = "code,name,countryCode,destinationCode,city,address,postalCode,categoryCode,phones,images"


async def destination_hotels(client: HotelbedsClient, destination_code: str) -> list[int]:
    """The destination's hotel codes (their content goes into the content cache)."""
    now = time.time()
    if (entry := _destination_hotels.get(destination_code)) and now - entry[0] < DESTINATION_HOTELS_TTL_SECONDS:
        return entry[1]
    async with _destination_locks.setdefault(destination_code, asyncio.Lock()):
        if (entry := _destination_hotels.get(destination_code)) and time.time() - entry[0] < DESTINATION_HOTELS_TTL_SECONDS:
            return entry[1]
        codes: list[int] = []
        seen: set[int] = set()
        for page in range(DESTINATION_HOTELS_MAX_PAGES):
            first = page * CONTENT_PAGE + 1
            data = await client.destination_hotels(destination_code, settings.hotelbeds_language, first, first + CONTENT_PAGE - 1, CONTENT_FIELDS)
            raws = data.get("hotels") or []
            for raw in raws:
                if (item := normalize.content(raw)) and item.content.hid not in seen:
                    seen.add(item.content.hid)
                    codes.append(item.content.hid)
                    _content[item.content.hid] = (now, item)
            total = data.get("total") if isinstance(data.get("total"), int) else None
            if len(raws) < CONTENT_PAGE or (total is not None and first + CONTENT_PAGE - 1 >= total):
                break
        _destination_hotels[destination_code] = (time.time(), codes)
        _trim()
        return codes


def _trim() -> None:
    if len(_content) > MAX_CONTENT_CACHE:
        for code in sorted(_content, key=lambda key: _content[key][0])[: len(_content) - MAX_CONTENT_CACHE]:
            del _content[code]


def availability_body(request: HotelSearchRequest, hotel_codes: list[int], occupancy: dict) -> dict:
    return {
        "stay": {"checkIn": request.check_in.isoformat(), "checkOut": request.check_out.isoformat()},
        "occupancies": [occupancy],
        "hotels": {"hotel": hotel_codes[:AVAILABILITY_CODES]},
        "sourceMarket": settings.hotelbeds_source_market,
        "language": settings.hotelbeds_language,
        "filter": {"maxHotels": MAX_HOTELS},  # pay-at-hotel and package rates are dropped in normalize
    }


@dataclass(frozen=True)
class Found:
    hotels: list[normalize.HotelRates]
    content: dict[int, normalize.HotelDetails]
    content_failed: bool
    destination: str | None  # Hotelbeds' destination name, None when it has no match


async def search(request: HotelSearchRequest, destination_name: str, country_code: str | None, client: HotelbedsClient) -> Found:
    occupancy = one_occupancy(request)
    if occupancy is None:
        return Found([], {}, False, None)
    match = match_destination(await destination_list(client), destination_name, country_code)
    if match is None:
        return Found([], {}, False, None)
    codes = await destination_hotels(client, match["code"])
    if not codes:
        return Found([], {}, False, match["name"])
    data = await client.availability(availability_body(request, codes, occupancy))
    hotels = normalize.availability(data, request.check_in, request.check_out, occupancy["rooms"], occupancy["adults"], occupancy["children"])
    hotels.sort(key=lambda hotel: min(rate.amount for rate, _ in hotel.rates))
    hotels = hotels[:MAX_HOTELS]
    content, failed = await hotel_content([hotel.code for hotel in hotels], client)
    return Found(hotels, content, failed, match["name"])


async def hotel_content(codes: list[int], client: HotelbedsClient) -> tuple[dict[int, normalize.HotelDetails], bool]:
    now = time.time()
    found = {code: entry[1] for code in codes if (entry := _content.get(code)) and now - entry[0] < CONTENT_TTL_SECONDS}
    missing = [code for code in codes if code not in found]
    batches = [missing[i:i + CONTENT_BATCH] for i in range(0, len(missing), CONTENT_BATCH)]
    answers = await asyncio.gather(*(client.hotels(batch, settings.hotelbeds_language) for batch in batches), return_exceptions=True)
    failed = False
    for answer in answers:
        if isinstance(answer, Exception):
            failed = True
            logger.warning("Hotelbeds content failed", extra={"error_code": getattr(answer, "error_code", type(answer).__name__)})
            continue
        for raw in answer.get("hotels") or []:
            item = normalize.content(raw)
            if item:
                found[item.content.hid] = item
                _content[item.content.hid] = (now, item)
    _trim()
    return found, failed


async def rate_comments(client: HotelbedsClient, comments_id: str | None, check_in: date) -> str | None:
    """Best effort: a failure leaves the comments out (the booking still shows the hotel's terms on the voucher)."""
    if not comments_id:
        return None
    try:
        return normalize.rate_comments(await client.rate_comment(comments_id, check_in.isoformat(), settings.hotelbeds_language))
    except HotelbedsError as error:
        logger.warning("Hotelbeds rate comments not read", extra={"error_code": error.error_code})
        return None
