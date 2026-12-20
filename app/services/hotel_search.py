"""Hotel search on RateHawk and Hotelbeds (spec v3.0 Search > Hotels; D23, D24, D25).

- Both suppliers are asked at once (each can be switched off in Integrations); their hotels are merged, cheapest first.
  Hotelbeds: see app.services.hotelbeds_hotels. A supplier that fails while the other answers adds the D24 notice.

- Destination text or a chosen suggestion -> RateHawk region search, or hotel search for one hotel.
- RateHawk's search answer has rates but no hotel names: names, stars and city come from the Content
  API (100 hotels per call), cached in memory for CONTENT_TTL so repeat searches don't spend the limit.
- Selling price = supplier price + HOTEL_MARKUP_PERCENT (unset = 0). Rates arrive in USD until RateHawk's production key
  prices in PKR: with the USD -> PKR rate set in Settings (gateway#97) they are converted and sold in Rs, rounded up to a
  whole rupee; without it they stay in the supplier's currency (rounded up to a whole cent) and can't be booked.
- Callers get opaque hotel and rate IDs bound to them for FLIGHT_SEARCH_VALID_MINUTES (issue 395);
  supplier hashes stay here.
  Provider name only with "see supplier names", supplier cost only with "see cost and margin".
- Hotel Inventory (manual hotels) isn't served by the gateway yet (docs/backend-todo.md); D25 merges
  it into this list when it is.
"""

from __future__ import annotations

import asyncio
import logging
import secrets
import time
from collections import OrderedDict
from dataclasses import dataclass, field
from datetime import datetime, timezone
from decimal import ROUND_CEILING, ROUND_HALF_UP, Decimal

from fastapi import HTTPException

from app.core.agency_user import PartnerViewer, pricing_agency_of
from app.core.config import settings
from app.core.field_visibility import BackOfficeUser
from app.schemas.hotels import (
    DestinationSuggestView, DestinationView, HotelMoney, HotelProviderStatus, HotelRateView, HotelSearchRequest,
    HotelSearchView, HotelView,
)
from app.services import agency_pricing, hotelbeds_hotels, suppliers
from app.vendors.hotels.hotelbeds import normalize as hotelbeds_normalize
from app.vendors.hotels.hotelbeds.client import HotelbedsError, HotelbedsNotConfigured
from app.vendors.hotels.hotelbeds.client import configured_client as hotelbeds_client
from app.vendors.hotels.ratehawk import normalize
from app.vendors.hotels.ratehawk.client import RateHawkClient, RateHawkError, RateHawkNotConfigured, configured_client

logger = logging.getLogger(__name__)

MAX_SESSIONS = 500
#: Searches kept per partner client (for its rate listing), so partners can't push out other people's searches.
PARTNER_SESSIONS = 20
#: Hotels kept per search (cheapest first). Each 100 needs one Content API call (limit 30 a minute).
MAX_HOTELS = 300
CONTENT_BATCH = 100
CONTENT_TTL_SECONDS = 24 * 3600
MAX_CONTENT_CACHE = 20_000
MISSING_NOTICE = "Some results may be missing."
PROVIDER_LABEL = "RateHawk"
HOTELBEDS_LABEL = "Hotelbeds"
LABELS = {"ratehawk": PROVIDER_LABEL, "hotelbeds": HOTELBEDS_LABEL}


@dataclass(frozen=True)
class RateRef:
    hid: int
    match_hash: str | None
    book_hash: str | None
    rate: normalize.Rate | None = None
    hotel: normalize.HotelContent | None = None
    usd_to_pkr: Decimal | None = None
    supplier: str = "ratehawk"
    #: Hotelbeds only: rate key, rate type, rate comments id, lowest selling price.
    extra: hotelbeds_normalize.RateExtra | None = None


@dataclass
class HotelSearchSession:
    id: str
    user_id: str
    request: HotelSearchRequest
    expires_at: float
    hotels: dict[str, int] = field(default_factory=dict)
    rates: dict[str, RateRef] = field(default_factory=dict)
    views: dict[str, HotelView] = field(default_factory=dict)


_sessions: OrderedDict[str, HotelSearchSession] = OrderedDict()
_content: dict[int, tuple[float, normalize.HotelContent]] = {}


def _now() -> float:
    return time.time()


def _store(session: HotelSearchSession, keep_own: int | None = None) -> None:
    now = _now()
    for key in [key for key, value in _sessions.items() if value.expires_at <= now]:
        del _sessions[key]
    if keep_own:  # this user's oldest searches beyond keep_own go first
        own = [key for key, value in _sessions.items() if value.user_id == session.user_id]
        for key in own[: max(0, len(own) - keep_own + 1)]:
            del _sessions[key]
    _sessions[session.id] = session
    while len(_sessions) > MAX_SESSIONS:
        _sessions.popitem(last=False)


def get_session(search_id: str, user_id: str) -> HotelSearchSession | None:
    session = _sessions.get(search_id)
    if session is None or session.user_id != user_id or session.expires_at <= _now():
        return None
    return session


# ---------- money ----------

def to_minor(amount: Decimal) -> int:
    return int((amount * 100).quantize(Decimal("1"), ROUND_HALF_UP))


def selling_minor(cost: Decimal) -> int:
    percent = settings.hotel_markup_percent or Decimal("0")
    return int((cost * 100 * (1 + percent / 100)).quantize(Decimal("1"), ROUND_CEILING))


@dataclass(frozen=True)
class Price:
    currency: str
    selling_minor: int
    cost_minor: int  # the supplier price in `currency` (converted when sold in Rs)


def price(amount: Decimal, currency: str, usd_to_pkr: Decimal | None, min_selling: Decimal | None = None,
          agency_id: str | None = None, supplier: str | None = None) -> Price:
    """The selling price of a supplier amount: in Rs (whole rupees, rounded up) when the supplier prices in PKR or the USD
    rate is set; otherwise in the supplier's currency. `min_selling` (same currency as `amount`): the lowest price the hotel
    allows (Hotelbeds' hotelMandatory sellingRate); the selling price is never below it.
    `agency_id` and `supplier`: then the agency's own rule on the whole stay (app.services.agency_pricing), never below the
    supplier price or `min_selling`."""
    percent = settings.hotel_markup_percent or Decimal("0")
    selling = amount * (1 + percent / 100)
    if min_selling is not None and min_selling > selling:
        selling = min_selling
    converted = currency == "USD" and bool(usd_to_pkr)
    if converted:
        amount, selling, currency = amount * usd_to_pkr, selling * usd_to_pkr, "PKR"
    if currency != "PKR":
        return Price(currency, int((selling * 100).quantize(Decimal("1"), ROUND_CEILING)), to_minor(amount))
    rupees = int(selling.quantize(Decimal("1"), ROUND_CEILING)) * 100
    rules = agency_pricing.parts(agency_id, "hotels", supplier, None, currency)
    if rules:  # `amount` is in Rs by now; the hotel's minimum may still be in the supplier's currency
        minimum = None if min_selling is None else to_minor(min_selling * usd_to_pkr if converted else min_selling)
        rupees = agency_pricing.apply(rupees, to_minor(amount), rules, floor_minor=minimum)
    return Price("PKR", rupees, to_minor(amount))


async def exchange_rate() -> Decimal | None:
    """The USD -> PKR rate from Settings; None when not set or the database can't be read (rates then stay in USD)."""
    from starlette.concurrency import run_in_threadpool

    from app.db import hotel_bookings

    try:
        return await run_in_threadpool(hotel_bookings.usd_to_pkr)
    except Exception as error:  # noqa: BLE001 - no database: search still works, unbookable in USD
        logger.warning("Hotel exchange rate not read", extra={"exception_type": type(error).__name__})
        return None


# ---------- suggestions ----------

async def suggest(query: str, client_factory=None, hotelbeds_factory=None, viewer: PartnerViewer | None = None) -> DestinationSuggestView:
    """RateHawk's cities, regions and hotels. When RateHawk is off or not connected, Hotelbeds' destinations (by name).
    With `viewer` (partner clients) only providers it may search are asked."""
    try:
        ratehawk_on = await suppliers.enabled("ratehawk")
        if viewer is not None:
            if not any(suppliers.visible_to(code, viewer) for code in LABELS):
                return DestinationSuggestView(destinations=[])
            ratehawk_on = ratehawk_on and suppliers.visible_to("ratehawk", viewer)
        if not ratehawk_on:
            raise RateHawkNotConfigured()
        client = (client_factory or configured_client)()
        data = await client.suggest(query, settings.ratehawk_language)
    except RateHawkNotConfigured:
        return await _hotelbeds_suggest(query, hotelbeds_factory, viewer)
    except RateHawkError as error:
        logger.warning("Hotel destination suggest failed", extra={"error_code": error.error_code})
        raise HTTPException(502, "Destinations can't be loaded right now.") from None
    return DestinationSuggestView(destinations=[DestinationView(**item) for item in normalize.destinations(data)[:20]])


async def _hotelbeds_suggest(query: str, hotelbeds_factory=None, viewer: PartnerViewer | None = None) -> DestinationSuggestView:
    if not await suppliers.enabled("hotelbeds") or (viewer is not None and not suppliers.visible_to("hotelbeds", viewer)):
        raise HTTPException(503, "Hotel search isn't connected.")
    try:
        items = await hotelbeds_hotels.destination_list((hotelbeds_factory or hotelbeds_client)())
    except HotelbedsNotConfigured:
        raise HTTPException(503, "Hotel search isn't connected.") from None
    except HotelbedsError as error:
        logger.warning("Hotelbeds destinations failed", extra={"error_code": error.error_code})
        raise HTTPException(502, "Destinations can't be loaded right now.") from None
    return DestinationSuggestView(destinations=[
        DestinationView(kind="region", id=None, name=item["name"], region_type="City", country_code=item.get("country_code"))
        for item in hotelbeds_hotels.suggest(items, query)])


# ---------- search ----------

def _guests(request: HotelSearchRequest) -> list[dict]:
    return [{"adults": room.adults, "children": list(room.children_ages)} for room in request.rooms]


async def _resolve(request: HotelSearchRequest, client: RateHawkClient) -> tuple[str, int, str]:
    """(kind, id, name). Free text takes RateHawk's first matching region, then its first hotel."""
    if request.destination_kind and request.destination_id:
        return request.destination_kind, request.destination_id, request.destination
    found = normalize.destinations(await client.suggest(request.destination, settings.ratehawk_language))
    for kind in ("region", "hotel"):
        match = next((item for item in found if item["kind"] == kind), None)
        if match:
            return kind, match["id"], match["name"]
    raise HTTPException(422, "Destination not found. Choose one from the list.")


async def _hotel_content(hids: list[int], client: RateHawkClient) -> tuple[dict[int, normalize.HotelContent], bool]:
    """Content for these hotels, from the cache or the Content API. Second value: a batch failed."""
    now = _now()
    found = {hid: entry[1] for hid in hids if (entry := _content.get(hid)) and now - entry[0] < CONTENT_TTL_SECONDS}
    missing = [hid for hid in hids if hid not in found]
    batches = [missing[i:i + CONTENT_BATCH] for i in range(0, len(missing), CONTENT_BATCH)]
    answers = await asyncio.gather(*(client.content_by_ids(batch, settings.ratehawk_language) for batch in batches),
                                   return_exceptions=True)
    failed = False
    for answer in answers:
        if isinstance(answer, Exception):
            failed = True
            logger.warning("Hotel content failed", extra={"error_code": getattr(answer, "error_code", type(answer).__name__)})
            continue
        for raw in answer:
            item = normalize.content(raw)
            if item:
                found[item.hid] = item
                _content[item.hid] = (now, item)
    if len(_content) > MAX_CONTENT_CACHE:
        for hid in sorted(_content, key=lambda key: _content[key][0])[: len(_content) - MAX_CONTENT_CACHE]:
            del _content[hid]
    return found, failed


def _rate_view(rate_id: str, ref: RateRef, viewer: BackOfficeUser) -> HotelRateView:
    rate = ref.rate
    priced = price(rate.amount, rate.currency, ref.usd_to_pkr, ref.extra.min_selling if ref.extra else None,
                   pricing_agency_of(viewer), ref.supplier)
    total = priced.selling_minor
    view = HotelRateView(
        id=rate_id, room_type=rate.room_name, board=rate.board, nights=rate.nights,
        total=HotelMoney(amount_minor=total, currency=priced.currency),
        per_night=HotelMoney(amount_minor=int((Decimal(total) / rate.nights).quantize(Decimal("1"), ROUND_CEILING)), currency=priced.currency),
        cancellation=rate.cancellation, free_cancellation_until=rate.free_cancellation_until,
        bookable=priced.currency == "PKR",
    )
    if viewer.visibility.cost_and_margin:
        view.supplier_cost = HotelMoney(amount_minor=priced.cost_minor, currency=priced.currency)
    return view


@dataclass
class _Supplier:
    """One supplier's part of a search."""
    code: str
    status: str  # responded | failed | not_configured
    destination: str | None = None
    hotels: list[tuple[normalize.HotelContent, list[RateRef]]] = field(default_factory=list)
    partial: bool = False


async def _ratehawk(request: HotelSearchRequest, usd_to_pkr: Decimal | None, client_factory=None) -> _Supplier:
    if not await suppliers.enabled("ratehawk"):  # turned off in Integrations
        return _Supplier("ratehawk", "not_configured")
    try:
        client = (client_factory or configured_client)()
        try:
            kind, destination_id, destination = await _resolve(request, client)
        except HTTPException:
            return _Supplier("ratehawk", "responded")  # RateHawk doesn't know this destination
        common = {
            "checkin": request.check_in.isoformat(), "checkout": request.check_out.isoformat(),
            "residency": settings.ratehawk_residency, "language": settings.ratehawk_language,
            "currency": settings.ratehawk_currency, "guests": _guests(request),
        }
        if kind == "hotel":
            data = await client.search_hotels(hids=[destination_id], **common)
        else:
            data = await client.search_region(region_id=destination_id, **common)
        found = normalize.search_results(data)
        found.sort(key=lambda hotel: min(rate.amount for rate in hotel.rates))
        found = found[:MAX_HOTELS]
        content, content_failed = await _hotel_content([hotel.hid for hotel in found], client)
    except RateHawkNotConfigured:
        return _Supplier("ratehawk", "not_configured")
    except RateHawkError as error:
        logger.warning("Hotel search failed", extra={"error_code": error.error_code})
        suppliers.record("ratehawk", False, error.error_code)
        return _Supplier("ratehawk", "failed")
    suppliers.record("ratehawk", True)
    out = _Supplier("ratehawk", "responded", destination=destination, partial=content_failed)
    for hotel in found:
        info = content.get(hotel.hid)
        if info is None:
            continue  # no name to show
        out.hotels.append((info, [RateRef(hotel.hid, rate.match_hash, rate.book_hash, rate, info, usd_to_pkr)
                                  for rate in sorted(hotel.rates, key=lambda r: r.amount)]))
    return out


async def _hotelbeds(request: HotelSearchRequest, destination: str, usd_to_pkr: Decimal | None, hotelbeds_factory=None) -> _Supplier:
    if not await suppliers.enabled("hotelbeds"):
        return _Supplier("hotelbeds", "not_configured")
    try:
        client = (hotelbeds_factory or hotelbeds_client)()
        found = await hotelbeds_hotels.search(request, destination, None, client)
    except HotelbedsNotConfigured:
        return _Supplier("hotelbeds", "not_configured")
    except HotelbedsError as error:
        logger.warning("Hotelbeds search failed", extra={"error_code": error.error_code})
        suppliers.record("hotelbeds", False, error.error_code)
        return _Supplier("hotelbeds", "failed")
    suppliers.record("hotelbeds", True)
    out = _Supplier("hotelbeds", "responded", destination=found.destination, partial=found.content_failed)
    for hotel in found.hotels:
        details = found.content.get(hotel.code)
        # Availability has the name, stars and city; content adds the address and photos (a missing one is not fatal).
        info = details.content if details else normalize.HotelContent(hid=hotel.code, name=hotel.name, star_rating=hotel.star_rating,
                                                                       city=hotel.city, country_code=None, address=None)
        out.hotels.append((info, [RateRef(hotel.code, None, rate.book_hash, rate, info, usd_to_pkr, supplier="hotelbeds", extra=extra)
                                  for rate, extra in sorted(hotel.rates, key=lambda pair: pair[0].amount)]))
    return out


async def _none(value):
    return value


async def search(request: HotelSearchRequest, viewer: BackOfficeUser, client_factory=None, hotelbeds_factory=None) -> HotelSearchView:
    session = HotelSearchSession(id=secrets.token_urlsafe(16), user_id=viewer.user_id, request=request,
                                 expires_at=_now() + settings.flight_search_valid_minutes * 60)
    expires_at = datetime.fromtimestamp(session.expires_at, timezone.utc)
    usd_to_pkr = await exchange_rate()
    await suppliers.current()  # issue 377: a Testing supplier is searched for Super Admin and Admin only
    skipped = lambda code: _Supplier(code, "not_configured")  # noqa: E731
    ask_ratehawk = suppliers.visible_to("ratehawk", viewer)
    ask_hotelbeds = suppliers.visible_to("hotelbeds", viewer)
    # Hotelbeds is matched by the destination's name: a chosen city's name (both suppliers are asked at once), else
    # RateHawk's resolved city when it found one, else the text typed. A single RateHawk hotel has no Hotelbeds counterpart.
    if request.destination_kind == "hotel":
        ratehawk = await _ratehawk(request, usd_to_pkr, client_factory) if ask_ratehawk else skipped("ratehawk")
        hotelbeds = _Supplier("hotelbeds", "responded")
    elif request.destination_kind == "region":
        ratehawk, hotelbeds = await asyncio.gather(
            _ratehawk(request, usd_to_pkr, client_factory) if ask_ratehawk else _none(skipped("ratehawk")),
            _hotelbeds(request, request.destination, usd_to_pkr, hotelbeds_factory) if ask_hotelbeds else _none(skipped("hotelbeds")))
    else:
        ratehawk = await _ratehawk(request, usd_to_pkr, client_factory) if ask_ratehawk else skipped("ratehawk")
        hotelbeds = (await _hotelbeds(request, ratehawk.destination or request.destination, usd_to_pkr, hotelbeds_factory)
                     if ask_hotelbeds else skipped("hotelbeds"))
    parts = [ratehawk, hotelbeds]
    destination = ratehawk.destination or hotelbeds.destination or request.destination
    responded = [part for part in parts if part.status == "responded"]
    if responded and not any(part.destination for part in responded) and not any(part.hotels for part in parts):
        raise HTTPException(422, "Destination not found. Choose one from the list.")

    entries = []
    for part in parts:
        for info, refs in part.hotels:
            hotel_id = secrets.token_urlsafe(9)
            session.hotels[hotel_id] = info.hid
            rate_views = []
            for ref in refs:
                rate_id = secrets.token_urlsafe(12)
                rate_view = _rate_view(rate_id, ref, viewer)
                if not suppliers.currency_allowed(rate_view.total.currency, viewer):
                    continue  # issue 377: agencies and the website see Rs rates only (after the USD to Rs conversion)
                session.rates[rate_id] = ref
                rate_views.append(rate_view)
            if not rate_views:
                session.hotels.pop(hotel_id, None)
                continue
            hotel_view = HotelView(
                id=hotel_id, name=info.name, star_rating=info.star_rating, city=info.city,
                country_code=info.country_code, address=info.address, images=list(info.images), rates=rate_views,
                source=LABELS[part.code] if viewer.visibility.supplier_names else None,
                testing=suppliers.marked_testing(part.code, viewer) or None,
            )
            session.views[hotel_id] = hotel_view
            entries.append(hotel_view)
    entries.sort(key=lambda hotel: min(rate.total.amount_minor for rate in hotel.rates) if hotel.rates else 0)
    _store(session, PARTNER_SESSIONS if isinstance(viewer, PartnerViewer) else None)
    configured = [part for part in parts if part.status != "not_configured"]
    status = "complete" if responded else "unavailable"
    view = HotelSearchView(search_id=session.id, expires_at=expires_at, status=status, destination=destination,
                           hotels=entries if responded else [])
    if responded and (any(part.partial for part in responded) or len(responded) < len(configured)) and entries:
        view.notice = MISSING_NOTICE
    if viewer.visibility.supplier_names:
        view.providers = [HotelProviderStatus(name=LABELS[part.code], status=part.status) for part in parts]
    return view
