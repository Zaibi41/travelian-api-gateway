"""Live flight search on Southair with server-side sessions (spec v3.0 D23, D24).

A search keeps its NLD and fare hashes on the server until the search expires; clients only get
opaque IDs bound to the user who searched. Selling price = supplier fare + configured
flight markup per passenger; without a markup no price is returned.
"""

from __future__ import annotations

import asyncio
import logging
import re
import secrets
import time
from collections import OrderedDict
from collections.abc import Awaitable
from dataclasses import dataclass, field, replace
from datetime import datetime, timezone
from decimal import ROUND_CEILING, ROUND_HALF_UP, Decimal

from app.core.agency_user import PartnerViewer, pricing_agency_of
from app.core.config import settings
from app.core.test_provider import TEST_PROVIDER
from app.core.field_visibility import BackOfficeUser
from app.schemas.flights import FlightSearchRequest
from app.schemas.live_flights import (FareView, FlightMoney, PassengerPrice, FlightSearchView, FlightView, ItineraryFareView, ItineraryLegFare,
                                      ItineraryView, JourneyView, ProviderStatus, SegmentView)
from app.vendors.flights.southair import normalize
from app.vendors.flights.southair.client import NAME, SouthairClient, SouthairError, SouthairNotConfigured, configured_client
from app.services import agency_pricing, baggage, restricted_airlines, suppliers, travelian_test
from app.services import flight_pricing_rules as pricing_rules
from app.vendors.flights.sooperfare import client as sooperfare
from app.vendors.flights.sooperfare import normalize as sf_normalize
from app.vendors.flights.kyte import client as kyte
from app.vendors.flights.kyte import normalize as ky_normalize
from app.vendors.flights.hitit import client as hitit
from app.vendors.flights.hitit import normalize as ht_normalize

logger = logging.getLogger(__name__)

MAX_SESSIONS = 500
#: D24, for partial results once a second provider is added; never sent with no results.
MISSING_NOTICE = "Some results may be missing."


@dataclass(frozen=True)
class FareRef:
    direction: str
    route_key: str
    flight_key: str
    fare_code: str
    fare_hash: str
    adult_total: normalize.Amount | None
    #: The flight as shown (airline, number, times, fare, baggage): saved as the booking's itinerary.
    segment: dict | None = None
    #: "southair" or "sooperfare". SooperFare fares carry `sf`: its airline (provider id), flight and fare signatures.
    provider: str = "southair"
    sf: "SfRef | None" = None
    #: Kyte fares carry `ky`: the offer (one per direction), the shopping flow's transaction id and the search prices.
    ky: "KyRef | None" = None
    #: Hitit (PIA) fares carry `ht`: the offer, its shopping response and the search prices.
    ht: "HtRef | None" = None
    #: Who it is sold to (b2c or b2b), for the pricing rules: set by the search, the same at reprice and hold.
    channel: str = "b2c"
    #: The agency it is sold to (its own pricing rules, issue 379); None for Travelian and the website.
    agency_id: str | None = None
    #: Multi-city: which searched flight this fare is for (1, 2, ...); 0 for one-way and round trip.
    leg: int = 0
    #: The supplier's base fare per adult at the search, in minor units, for a pricing rule on the base fare (SooperFare
    #: sends one; None: unknown, the rule uses the total fare).
    adult_base_minor: int | None = None
    #: Whether the fare is refundable, as the search showed it (the quotation image's refund tag); None: not known.
    refundable: bool | None = None


@dataclass(frozen=True)
class SfRef:
    provider_id: str  # SooperFare's airline identifier: PA, PF, PK, ONEAPI, ...
    flight_signature: str
    fare_signature: str


@dataclass(frozen=True)
class KyRef:
    offer_id: str
    transaction_id: str
    currency: str
    each: tuple[tuple[str, int], ...]  # supplier price per passenger type at search, minor units
    total_minor: int
    passengers: tuple[tuple[str, str], ...] = ()  # Kyte's passenger ids for this offer, in order


@dataclass(frozen=True)
class HtRef:
    offer_id: str
    response_id: str
    currency: str
    each: tuple[tuple[str, int], ...]  # supplier price per passenger type at search, minor units
    total_minor: int
    passengers: tuple[tuple[str, str], ...] = ()  # Hitit's passenger ids for this answer, in order
    #: The same flight and fare in a later search: flight numbers with departure times, and the fare basis codes.
    flight_key: str = ""
    fare_basis: tuple[str, ...] = ()


@dataclass
class SearchSession:
    id: str
    user_id: str
    request: FlightSearchRequest
    nld: str
    expires_at: float
    fares: dict[str, FareRef] = field(default_factory=dict)
    channel: str = "b2c"
    agency_id: str | None = None


_sessions: OrderedDict[str, SearchSession] = OrderedDict()
_account_currency: str | None = None


def _now() -> float:
    return time.time()


def search_expires_at(supplier_expiries: tuple[str | None, ...] = ()) -> float:
    """When a search whose results are ready now expires (issue #395): FLIGHT_SEARCH_VALID_MINUTES from now, or
    earlier when a supplier's own fare validity ends sooner. A time that is unreadable, has no time zone or has
    already passed is ignored: it would expire the whole search the moment it is shown."""
    now = _now()
    expires_at = now + settings.flight_search_valid_minutes * 60
    for value in supplier_expiries:
        try:
            given = datetime.fromisoformat(value or "")
        except ValueError:
            continue
        if given.tzinfo and now < given.timestamp() < expires_at:
            expires_at = given.timestamp()
    return expires_at


def _store(session: SearchSession) -> None:
    now = _now()
    for key in [key for key, value in _sessions.items() if value.expires_at <= now]:
        del _sessions[key]
    _sessions[session.id] = session
    while len(_sessions) > MAX_SESSIONS:
        _sessions.popitem(last=False)


def get_session(search_id: str, user_id: str) -> SearchSession | None:
    session = _sessions.get(search_id)
    if session is None or session.user_id != user_id or session.expires_at <= _now():
        return None
    return session


def money_text(amount_minor: int, currency: str) -> str:
    """User-facing amount: "Rs 13,997" for PKR (AGENTS.md), otherwise the currency code."""
    label = "Rs" if currency.upper() == "PKR" else currency.upper()
    whole, paisa = divmod(amount_minor, 100)
    return f"{label} {whole:,}" + (f".{paisa:02d}" if paisa else "")


def to_minor(amount: Decimal) -> int:
    return int((amount * 100).quantize(Decimal("1"), ROUND_HALF_UP))


def _whole_rupees_up(minor: Decimal | int) -> int:
    return int((Decimal(minor) / 100).quantize(Decimal("1"), ROUND_CEILING) * 100)


def rule_minor(adjust: "int | pricing_rules.Adjust", cost_minor: int, base_minor: int | None = None) -> int:
    """The pricing rule's amount per passenger: a fixed amount as given, or the rules (app.services.flight_pricing_rules)
    worked out on this supplier price and base fare (None: the supplier sent no base fare, so a rule on the base fare
    doesn't apply; travelian#300)."""
    return adjust.minor(cost_minor, base_minor) if isinstance(adjust, pricing_rules.Adjust) else adjust


def sell(cost_minor: int, adjust_minor: "int | pricing_rules.Adjust" = 0, base_minor: int | None = None, exact: bool = False) -> int | None:
    """Per passenger: the supplier cost + FLIGHT_MARKUP_PERCENT + FLIGHT_MARKUP_FIXED_MINOR + the flight pricing rule's
    amount (adjust_minor: Rs per passenger, or the rules worked out on this cost and base fare, may be negative:
    app.services.flight_pricing_rules), rounded up to a whole rupee. A negative rule takes its full amount off, even below the supplier cost (the owner's choice: Rs 28,000 with
    a -100 rule sells at Rs 27,900); the price is never below Rs 1. No markup or rule: the supplier cost itself (0%
    markup, the same rule as group fares). Never a multiplier in code.
    exact (travelian#432, the Travelian Test fares only): the price is the cost itself, Rs 20, with no markup and no rule."""
    if exact:
        return cost_minor
    percent = max(settings.flight_markup_percent, Decimal(0))
    fixed = max(settings.flight_markup_fixed_minor, 0)
    raw = Decimal(cost_minor) * (1 + percent / 100) + fixed + rule_minor(adjust_minor, cost_minor, base_minor)
    price = max(_whole_rupees_up(raw), RUPEE_MINOR)
    if isinstance(adjust_minor, pricing_rules.Adjust):  # then the agency's own rule, never below the cost (issue 379)
        price = agency_pricing.apply(price, cost_minor, adjust_minor.agency, base_minor)
    return price


RUPEE_MINOR = 100


def lowest_selling(cost_minor: int, adjust_minor: "int | pricing_rules.Adjust", base_minor: int | None = None) -> int:
    """The lowest selling price per passenger a booking may have: the supplier cost, less a negative rule's amount.
    Anything lower (e.g. the cost went up after the price was confirmed) is refused: revalidate."""
    return cost_minor + min(rule_minor(adjust_minor, cost_minor, base_minor), 0)


def fee_share(fee_minor: int, adults: int) -> int:
    """SooperFare's per-booking platform fee, passed on per adult: split across the adults and rounded up to a whole
    rupee, so adults x share always covers the fee."""
    if fee_minor <= 0:
        return 0
    return int((Decimal(fee_minor) / max(adults, 1) / 100).quantize(Decimal("1"), ROUND_CEILING) * 100)


def sf_search_share(adults: int) -> int:
    """The fee share used for search prices (the real fee comes with SooperFare's quote)."""
    return fee_share(max(settings.sooperfare_platform_fee_minor, 0), adults)


async def account_currency(client: SouthairClient) -> str | None:
    """The agent account's currency (profile office.currency), used when a fare has none."""
    global _account_currency
    if _account_currency is None:
        try:
            office = (await client.profile()).get("office") or {}
        except SouthairError:
            return None
        currency = str(office.get("currency") or "").strip().upper()
        _account_currency = currency if len(currency) == 3 and currency.isalpha() else None
    return _account_currency


def fare_currency(total: normalize.Amount | None, fallback: str | None) -> str | None:
    return (total.currency if total and total.currency else fallback) if total else None


def passenger_counts(request: FlightSearchRequest) -> list[tuple[str, int]]:
    """The searched travelers per type; a type with nobody is left out."""
    return [(kind, number) for kind, number in (("ADT", request.adults), ("CHD", request.children), ("INF", request.infants)) if number]


def selling_by_type(counts: list[tuple[str, int]], cost_each: dict[str, int], adult_extra: int = 0,
                    adjust_minor: "int | pricing_rules.Adjust" = 0, base_each: dict[str, int] | None = None,
                    exact: bool = False) -> list[tuple[str, int, int]] | None:
    """[(type, count, selling each)] for the searched travelers: each type's own supplier price per passenger with the
    markup (the same rule as reprice); adult_extra is SooperFare's platform fee share per adult. None when any searched
    type has no supplier price or no selling price (never guessed from the adult's price)."""
    rows = []
    for kind, number in counts:
        cost = cost_each.get(kind)
        selling = sell(cost, adjust_minor, (base_each or {}).get(kind), exact) if cost is not None else None
        if selling is None:
            return None
        rows.append((kind, number, selling + (adult_extra if kind == "ADT" else 0)))
    return rows or None


def base_split(rows: list[tuple[str, int, int]], base_each: dict[str, int] | None, currency: str) -> tuple[FlightMoney, FlightMoney] | None:
    """The airline's base fare for all travelers and the rest of the total (taxes and fees), only when the supplier sent
    a base fare for every type priced (travelian#300). Never estimated: None means show the total only."""
    if not rows or not base_each or any(kind not in base_each for kind, _, _ in rows):
        return None
    base = sum(number * base_each[kind] for kind, number, _ in rows)
    total = sum(number * each for _, number, each in rows)
    if not 0 < base <= total:
        return None
    return FlightMoney(amount_minor=base, currency=currency), FlightMoney(amount_minor=total - base, currency=currency)


def _set_total(view: FareView, rows: list[tuple[str, int, int]] | None, currency: str, base_each: dict[str, int] | None = None) -> None:
    """The fare's total for all travelers (travelian#113), so no page multiplies a per-adult price, and its base fare /
    taxes split when the supplier sent the base fare (travelian#300)."""
    if not rows:
        return
    view.total_price = FlightMoney(amount_minor=sum(number * each for _, number, each in rows), currency=currency)
    view.passenger_prices = [PassengerPrice(type=kind, count=number, selling_each=FlightMoney(amount_minor=each, currency=currency))  # type: ignore[arg-type]
                             for kind, number, each in rows]
    split = base_split(rows, base_each, currency)
    if split:
        view.base_total, view.taxes_total = split


def _set_saving(view: "FareView | ItineraryFareView", counts: list[tuple[str, int]], cost_each: dict[str, int], adult_extra: int = 0,
                adjust_minor: "int | pricing_rules.Adjust" = 0, base_each: dict[str, int] | None = None) -> None:
    """Issue 328: when the pricing rule takes money off this fare (a negative rule, e.g. PIA -3%), the total it would sell
    at without the rule (original_total) and the difference (saving), so results can show ~~original~~ price, Save Rs X.
    Nothing when the rule adds to the price or there is no rule. Uses the same per-type prices as total_price."""
    if view.total_price is None or not counts:
        return
    if any(kind not in cost_each for kind, _ in counts):
        return
    if sum(number * rule_minor(adjust_minor, cost_each[kind], (base_each or {}).get(kind)) for kind, number in counts) >= 0:
        return
    own = adjust_minor.agency if isinstance(adjust_minor, pricing_rules.Adjust) else ()
    rows = selling_by_type(counts, cost_each, adult_extra, pricing_rules.Adjust(agency=own), base_each)  # without the global rule only
    if not rows:
        return
    original = sum(number * each for _, number, each in rows)
    saving = original - view.total_price.amount_minor
    if saving > 0:
        currency = view.total_price.currency
        view.original_total = FlightMoney(amount_minor=original, currency=currency)
        view.saving = FlightMoney(amount_minor=saving, currency=currency)


def southair_cost_each(fare: normalize.Fare, currency: str) -> dict[str, int]:
    """Southair's supplier price per passenger type: the adult's search total (live: ACC, the same for any mix), and a
    child's or infant's only when the fare sent its own TOTAL in the same currency."""
    costs = {"ADT": to_minor(fare.adult_total.value)} if fare.adult_total else {}
    for kind, amount in fare.other_totals.items():
        if (amount.currency or currency) == currency:
            costs[kind] = to_minor(amount.value)
    return costs


def sooperfare_cost_each(fare: sf_normalize.Fare, counts: list[tuple[str, int]]) -> dict[str, int]:
    """SooperFare prices the searched mix: per type, its total for that many travelers. A type is used only when its
    count is the one searched and the total splits evenly per passenger (as reprice requires)."""
    costs = {}
    for kind, number in counts:
        count, total = fare.per_type.get(kind, (0, 0))
        if count == number and total % number == 0:
            costs[kind] = total // number
    return costs


def sooperfare_base_each(fare: "sf_normalize.Fare | sf_normalize.Quote", counts: list[tuple[str, int]]) -> dict[str, int]:
    """SooperFare's base fare per passenger of each type, when it sent one for the searched count and it splits evenly."""
    bases = {}
    for kind, number in counts:
        count, total = fare.base_per_type.get(kind, (0, 0))
        if number and count == number and total % number == 0:
            bases[kind] = total // number
    return bases


def _fare_view(fare_id: str, fare: normalize.Fare, viewer: BackOfficeUser, fallback_currency: str | None,
               counts: list[tuple[str, int]] | None = None, ref: "FareRef | None" = None) -> FareView:
    view = FareView(id=fare_id, name=fare.code, meal=fare.meal, baggage=fare.baggage.short(), baggage_detail=fare.baggage.detail(),
                    refund=fare.refund, time_limit=fare.time_limit)
    currency = fare_currency(fare.adult_total, fallback_currency)
    if fare.adult_total and currency:
        cost = to_minor(fare.adult_total.value)
        adjust = pricing_rules.for_fare(ref, currency) if ref else pricing_rules.NO_RULE
        selling = sell(cost, adjust)
        if selling is not None:
            view.selling_price = FlightMoney(amount_minor=selling, currency=currency)
            costs = southair_cost_each(fare, currency)
            _set_total(view, selling_by_type(counts or [("ADT", 1)], costs, adjust_minor=adjust), currency)
            _set_saving(view, counts or [("ADT", 1)], costs, adjust_minor=adjust)
        if viewer.visibility.cost_and_margin:
            view.supplier_cost = FlightMoney(amount_minor=cost, currency=currency)
    if viewer.visibility.supplier_names:
        view.supplier = NAME
    return view


def _gap_minutes(arrived: str | None, departs: str | None) -> int | None:
    """Minutes between two local times at the same airport ("YYYY-MM-DDTHH:MM"); None when either is missing or out of order."""
    try:
        minutes = int((datetime.fromisoformat(departs) - datetime.fromisoformat(arrived)).total_seconds() // 60)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return None
    return minutes if minutes >= 0 else None


#: A flight number's airline: two letters/digits, at least one a letter, then the digits ("TK8050", "9P 842").
_FLIGHT_PREFIX = re.compile(r"^\s*([A-Z0-9]{2})[\s-]*\d", re.IGNORECASE)


def _airline_code(value) -> str | None:
    if isinstance(value, re.Match):
        value = value.group(1)
    text = str(value or "").strip().upper()
    return text if re.fullmatch(r"[A-Z0-9]{2,3}", text) and re.search(r"[A-Z]", text) else None


def _name(value) -> str | None:
    text = " ".join(str(value or "").split())
    return text[:80] or None


def sf_card_airline(flight: "sf_normalize.Flight") -> tuple[str | None, str | None]:
    """The airline a SooperFare flight card is listed under: the airline on every segment's flight number when they all
    agree, else the option's carrier. SooperFare's option carrier can be the airline that issues the ticket: on LHE-IST
    30 Dec 2026 TK715 was also sold on PIA stock (carrier PK, segment TK715 with no carrier code), so the card said PIA
    and the Turkish Airlines filter hid it (issue 322). Each segment's airline is read as the segment line shows it: its
    carrier code, else its flight number's prefix. Display only: pricing rules and booking keep the option's carrier."""
    views = segment_views(flight.segments)
    codes = {view.airline_code for view in views}
    if not views or len(codes) != 1 or None in codes:
        return flight.airline_code, flight.airline_name
    code = codes.pop()
    if code == flight.airline_code:
        return flight.airline_code, flight.airline_name
    from app.services.itinerary_pdf import AIRLINES
    from app.vendors.flights.sooperfare.normalize import AIRLINE_NAMES

    return code, next((view.airline_name for view in views if view.airline_name), None) or AIRLINE_NAMES.get(code) or AIRLINES.get(code)


def segment_views(segments) -> list[SegmentView]:
    """A flight's connection, flight by flight, with the time on the ground at each stop (#37, #83, #84, #119, #122).
    Every segment must name both airports, else none are returned (the stop list alone is then all there is)."""
    rows = [dict(row) for row in segments or []]
    if not rows or not all(row.get("origin") and row.get("destination") for row in rows):
        return []
    # The supplier's own name for an airline code: SooperFare names a segment's airline only as its operating airline.
    names = {_airline_code(row.get(code)): _name(row.get(name)) for code, name in (("operating", "operating_name"), ("airline_code", "airline_name"))
             for row in rows if _airline_code(row.get(code)) and _name(row.get(name))}
    views = []
    for index, row in enumerate(rows):
        layover = _gap_minutes(rows[index - 1].get("arrival_local"), row.get("departure_local")) if index else None
        minutes = row.get("duration_minutes")
        code = _airline_code(row.get("airline_code")) or _airline_code(_FLIGHT_PREFIX.match(str(row.get("flight_number") or "")))
        operating = _airline_code(row.get("operating"))
        codeshare = bool(operating and operating != code)
        views.append(SegmentView(
            flight_number=row.get("flight_number") or None, airline_code=code, airline_name=_name(row.get("airline_name")) or names.get(code),
            operating_code=operating if codeshare else None, operating_name=_name(row.get("operating_name")) if codeshare else None,
            origin=str(row["origin"]).upper(), destination=str(row["destination"]).upper(),
            departure_local=row.get("departure_local"), arrival_local=row.get("arrival_local"),
            duration_minutes=minutes if isinstance(minutes, int) and not isinstance(minutes, bool) and minutes > 0 else None,
            layover_minutes=layover,
        ))
    return views


def _layovers(segments) -> dict:
    """{"layovers": minutes on the ground at each stop, in order, "segments": its flights one by one} for a connection;
    nothing for a direct flight. Documents print a row for each flight (travelian#558)."""
    views = segment_views(segments)
    if len(views) < 2:
        return {}
    return {"layovers": [view.layover_minutes for view in views[1:]],
            "segments": [view.model_dump(exclude_none=True, exclude={"layover_minutes"}) for view in views]}


def _cabin(segments, fare_cabin: str | None = None) -> dict:
    """{"cabin_class": the supplier's cabin} for a stored itinerary entry (gateway#104), from the fare or else from each of
    its flights (different ones joined: "economy / business"); nothing when the supplier didn't give it for all of them.
    Not the "cabin" key: the customer documents read that one."""
    if fare_cabin:
        return {"cabin_class": fare_cabin}
    cabins = [str(row.get("cabin") or "").strip() for row in segments or []]
    return {"cabin_class": " / ".join(dict.fromkeys(cabins))} if cabins and all(cabins) else {}


def segment(direction: str, leg: normalize.Leg, flight: normalize.Flight, fare: normalize.Fare) -> dict:
    """One flight of a booking's itinerary, as the supplier described it. No passenger data."""
    return {
        "direction": direction, "origin": leg.origin, "destination": leg.destination,
        "airline_code": flight.airline_code, "airline_name": flight.airline_name, "flight_number": flight.flight_number,
        "departure_local": flight.departure_local, "arrival_local": flight.arrival_local,
        "duration_minutes": flight.duration_minutes, "stops": flight.stops, "stop_cities": list(flight.stop_cities),
        "fare_name": fare.code, "baggage": fare.baggage.short(), "baggage_parts": baggage.to_dict(fare.baggage), "meal": fare.meal,
        **_layovers(flight.segments),
    }


SOOPERFARE = "sooperfare"
#: The whole SooperFare part of a search (availability, then every airline in parallel) stops waiting after this.
SOOPERFARE_SEARCH_SECONDS = 25


def _search_args(request: FlightSearchRequest) -> dict:
    return dict(origin=request.origin, destination=request.destination, departure=request.departure_date,
                return_date=request.return_date, adults=request.adults, children=request.children, infants=request.infants,
                cabin=request.cabin, trip=[(leg.origin, leg.destination, leg.departure_date) for leg in request.legs] if request.legs else None)


async def _southair_part(request: FlightSearchRequest, client_factory):
    client = (client_factory or configured_client)()
    try:
        data = await client.search(
            origin=request.origin, destination=request.destination, departure=request.departure_date,
            return_date=request.return_date, adults=request.adults, children=request.children, infants=request.infants,
        )
    except SouthairError as error:
        if error.error_code == "sector_not_served":
            return "", [], None  # it answered: it has no flights on this route, so nothing is missing
        raise
    nld, legs = normalize.legs(data)
    if not nld:
        raise SouthairError("invalid_response", "The flight supplier returned an unusable response.")
    currency = await account_currency(client) if any(f.adult_total and not f.adult_total.currency for leg in legs for fl in leg.flights for f in fl.fares) else None
    return nld, legs, currency


#: SooperFare's list of airlines that fly a route changes rarely: kept per route for AIRLINES_TTL_SECONDS so the airline
#: searches start at once instead of after an availability call (~0.8 s). Fares are never cached here.
AIRLINES_TTL_SECONDS = 6 * 3600
_airlines: dict[tuple, tuple[float, list[str]]] = {}


async def _airlines_for(client, request: FlightSearchRequest, args: dict) -> list[str]:
    route = tuple((leg.origin, leg.destination) for leg in request.legs) if request.legs else (request.origin, request.destination)
    key = (route, request.return_date is not None, request.cabin)
    cached = _airlines.get(key)
    if cached and cached[0] > time.monotonic():
        return cached[1]
    ids = await client.availability(**args)
    if ids:
        _airlines[key] = (time.monotonic() + AIRLINES_TTL_SECONDS, ids)
    return ids


#: "Fares on request" (Flynas): each option is priced by one more call; more options than this are left unpriced.
ON_REQUEST_MAX = 12
ON_REQUEST_AT_ONCE = 4
ON_REQUEST_SECONDS = 10


async def _price_on_request(client, provider_id: str, answer: dict) -> dict:
    """SooperFare answers some airlines' options with fares_on_request: their real fares (bundles) come from one more call
    per option, which keeps the search and option refs. An option that can't be priced is left out (logged), as before."""
    wanted = sf_normalize.on_request(answer)
    if not wanted:
        return answer
    if len(wanted) > ON_REQUEST_MAX:
        logger.warning("SooperFare fares on request: options left unpriced", extra={"airline": provider_id, "count": len(wanted) - ON_REQUEST_MAX})
    gate = asyncio.Semaphore(ON_REQUEST_AT_ONCE)

    async def price(search_ref: str, leg_ref: str):
        async with gate:
            return await client.fares(search_ref, leg_ref)

    async def safe(search_ref: str, leg_ref: str):
        try:
            return await asyncio.wait_for(price(search_ref, leg_ref), ON_REQUEST_SECONDS)
        except (sooperfare.SooperfareError, TimeoutError) as error:
            logger.warning("SooperFare fares on request failed", extra={"airline": provider_id, "error_code": _error_code(error)})
            return None

    priced = await asyncio.gather(*(safe(*refs) for refs in wanted[:ON_REQUEST_MAX]))
    return sf_normalize.with_fares(answer, [item for item in priced if item])


async def sooperfare_results(request: FlightSearchRequest, factory=None, provider_ids: list[str] | None = None) -> list[sf_normalize.Result]:
    """SooperFare: the airlines it can search for this trip, then each of them in parallel. An airline that fails is
    left out (logged); raises SooperfareError only when no airline answered."""
    client = (factory or sooperfare.SooperfareClient)()
    args = _search_args(request)
    ids = provider_ids if provider_ids is not None else await _airlines_for(client, request, args)
    answers = await asyncio.gather(*(client.search(provider=pid, **args) for pid in ids), return_exceptions=True)
    answers = await asyncio.gather(*(_price_on_request(client, pid, answer) if isinstance(answer, dict) else _as_is(answer)
                                     for pid, answer in zip(ids, answers)))
    results, failures = [], 0
    for pid, answer in zip(ids, answers):
        if isinstance(answer, BaseException):
            failures += 1
            logger.warning("SooperFare airline search failed", extra={"airline": pid, "error_code": getattr(answer, "error_code", type(answer).__name__)})
            continue
        results.extend(sf_normalize.parse_search(answer, request.origin, two_way=request.return_date is not None,
                                                 flights_per_option=len(request.legs) if request.legs else None))
    if ids and failures == len(ids):
        raise sooperfare.SooperfareError("all_failed", "The flight supplier couldn't search right now.")
    return results


async def _as_is(value):
    return value


def _sf_segment(direction: str, flight: sf_normalize.Flight, fare: sf_normalize.Fare, leg: int = 0) -> dict:
    return {**({"leg": leg} if leg else {}),
        "direction": direction, "origin": flight.origin, "destination": flight.destination,
        "airline_code": flight.airline_code, "airline_name": flight.airline_name, "flight_number": flight.flight_number,
        "departure_local": flight.departure_local, "arrival_local": flight.arrival_local,
        "duration_minutes": flight.duration_minutes, "stops": flight.stops, "stop_cities": list(flight.stop_cities),
        "fare_name": fare.name, "baggage": fare.baggage.short(), "baggage_parts": baggage.to_dict(fare.baggage), "meal": None,
        "operating_codes": sorted({s["operating"] for s in flight.segments if s.get("operating")}),
        **_cabin(flight.segments),
        **_layovers(flight.segments),
    }


def _sf_fare_view(fare_id: str, fare: sf_normalize.Fare, viewer: BackOfficeUser, adults: int = 1,
                  counts: list[tuple[str, int]] | None = None, ref: "FareRef | None" = None) -> FareView:
    view = FareView(id=fare_id, name=fare.name, baggage=fare.baggage.short(), baggage_detail=fare.baggage.detail(), refund=fare.refund, refundable=fare.refundable)
    each = fare.adult_each_minor
    if each is not None:
        adjust = pricing_rules.for_fare(ref, fare.currency) if ref else pricing_rules.NO_RULE
        counts = counts or [("ADT", adults)]
        selling = sell(each, adjust, fare.adult_base_each_minor)
        if selling is not None:
            view.selling_price = FlightMoney(amount_minor=selling + sf_search_share(adults), currency=fare.currency)
            bases = sooperfare_base_each(fare, counts)
            costs = sooperfare_cost_each(fare, counts)
            _set_total(view, selling_by_type(counts, costs, sf_search_share(adults), adjust, bases), fare.currency, bases)
            _set_saving(view, counts, costs, sf_search_share(adults), adjust, bases)
        if viewer.visibility.cost_and_margin:
            view.supplier_cost = FlightMoney(amount_minor=each, currency=fare.currency)
    if viewer.visibility.supplier_names:
        view.supplier = sooperfare.NAME
    return view


def _fare_sort_key(view: FareView) -> tuple[bool, int]:
    price = view.total_price or view.selling_price
    return (price is None, price.amount_minor if price else 0)


def _add_sooperfare(session: SearchSession, results: list[sf_normalize.Result], viewer: BackOfficeUser,
                    flights_by_direction: dict[str, list[tuple[str, FlightView]]]) -> None:
    """Each distinct SooperFare flight once per direction, with its fares. A return selection is matched to a bookable
    option (outbound + return of the same airline) when it is priced.
    One-way: SooperFare can send the same flight in several options, each with its own fares (LHE-CDG Qatar on
    8 December 2026: "Economy Classic" at Rs 189,261, 206,391 and 222,181 in three options). Every fare of every copy is
    kept on the one flight, cheapest first; only the same fare at the same price is shown once. The copies share the fare
    signature ("Economy Classic|T|1"), so booking finds the copy by its price (sf_price_selection). Return searches keep the first copy only, since a return
    booking needs both fares from one option."""
    seen: dict[tuple[str, str, str], tuple[FlightView, set[tuple[str, int | None]]]] = {}
    one_way = session.request.return_date is None
    for result in results:
        for option in result.options:
            for index, flight in enumerate(option.flights):
                direction = "outbound" if index == 0 else "return"
                key = (result.provider, direction, flight.signature)
                if key in seen and not one_way:
                    continue
                fare_views = []
                signatures = seen[key][1] if key in seen else set()
                for fare in flight.fares:
                    same = (fare.signature, fare.adult_each_minor)  # copies share a signature but not always a price
                    if same in signatures:
                        continue
                    signatures.add(same)
                    fare_id = secrets.token_urlsafe(12)
                    each = fare.adult_each_minor
                    session.fares[fare_id] = FareRef(
                        direction, f"{flight.origin}{flight.destination}", flight.signature, fare.name, "",
                        normalize.Amount(Decimal(each) / 100, fare.currency) if each is not None else None,
                        _sf_segment(direction, flight, fare), provider=SOOPERFARE,
                        sf=SfRef(result.provider, flight.signature, fare.signature), channel=session.channel,
                        agency_id=session.agency_id, adult_base_minor=fare.adult_base_each_minor,
                    )
                    fare_views.append(_sf_fare_view(fare_id, fare, viewer, session.request.adults, passenger_counts(session.request),
                                                    session.fares[fare_id]))
                if key in seen:
                    view = seen[key][0]
                    view.fares = sorted([*view.fares, *fare_views], key=_fare_sort_key)  # cheapest first; no price last
                    continue
                if one_way:
                    fare_views.sort(key=_fare_sort_key)
                card_code, card_name = sf_card_airline(flight)
                view = FlightView(
                    id=secrets.token_urlsafe(9), airline_code=card_code, airline_name=card_name,
                    flight_number=flight.flight_number, departure_local=flight.departure_local, arrival_local=flight.arrival_local,
                    duration_minutes=flight.duration_minutes, stops=flight.stops, stop_cities=flight.stop_cities,
                    segments=segment_views(flight.segments), fares=fare_views,
                )
                seen[key] = (view, signatures)
                flights_by_direction[direction].append((flight.departure_local or "", view))


#: Most fare combinations kept per option (3 fares on each of 4 flights = 81); the cheapest are kept past it.
MAX_COMBINATIONS = 81


def _combinations(flights: list[sf_normalize.Flight]) -> list[list[sf_normalize.Fare]]:
    """Every way to choose one fare per flight of an option, as SooperFare's own site lets you (a fare per direction,
    e.g. LHE-KHI Value with KHI-LHE Flexi), within its combinability list when it sends one (a fare's list names the next
    flight's fares it may be sold with). The same fare at the same price once; cheapest first, at most MAX_COMBINATIONS."""
    def unique(fares):
        seen, kept = set(), []
        for fare in sorted(fares, key=lambda fare: fare.adult_each_minor or 0):
            if (fare.signature, fare.adult_each_minor) not in seen:
                seen.add((fare.signature, fare.adult_each_minor))
                kept.append(fare)
        return kept

    chains: list[list[sf_normalize.Fare]] = [[fare] for fare in unique(flights[0].fares)]
    for flight in flights[1:]:
        options = unique(flight.fares)
        chains = [[*chain, fare] for chain in chains for fare in options
                  if not chain[-1].combinable or fare.ref_id in chain[-1].combinable]
    chains.sort(key=lambda chain: sum(fare.adult_each_minor or 0 for fare in chain))
    return chains[:MAX_COMBINATIONS]


def summed_base(bases: list[int | None]) -> int | None:
    """The fares' base fares added up; None when any is unknown (a rule on the base fare then doesn't apply)."""
    return None if not bases or any(base is None for base in bases) else sum(bases)  # type: ignore[misc]


def _with_percent_markup(cost_minor: int) -> int:
    """A supplier price with the percentage markup only, rounded up to a whole rupee (a flight's own part of a trip)."""
    percent = max(settings.flight_markup_percent, Decimal(0))
    return _whole_rupees_up(Decimal(cost_minor) * (1 + percent / 100))


def _leg_parts(trip_minor: int, later_minor: list[int]) -> list[int] | None:
    """A trip price split per flight: the later flights' own parts, the first flight the rest (what is charged once per
    trip), so the parts add up exactly. None when that would leave the first flight under Rs 1."""
    first = trip_minor - sum(later_minor)
    return [first, *later_minor] if first >= RUPEE_MINOR else None


def _itinerary_fare(refs: list[FareRef], fares: list[sf_normalize.Fare], fare_ids: list[str], viewer: BackOfficeUser,
                    request: FlightSearchRequest) -> ItineraryFareView:
    """One price for the whole trip, worked out as reprice does (search_selling_total): the flights' supplier prices
    added up, with the pricing rules of every fare, and SooperFare's platform fee share once."""
    names = list(dict.fromkeys(fare.name for fare in fares))
    refundable = None if any(fare.refundable is None for fare in fares) else all(fare.refundable for fare in fares)
    view = ItineraryFareView(
        id=secrets.token_urlsafe(12), fare_ids=fare_ids, name=" + ".join(names), refundable=refundable,
        legs=[ItineraryLegFare(name=fare.name, baggage=fare.baggage.short(), baggage_detail=fare.baggage.detail(), refund=fare.refund,
                               refundable=fare.refundable) for fare in fares],
        booking_mode="request" if any(restricted_airlines.segment_restricted(ref.segment) for ref in refs) else "hold",
    )
    currency = fares[0].currency
    if any(fare.adult_each_minor is None for fare in fares) or len({fare.currency for fare in fares}) != 1:
        return view
    adjust = pricing_rules.for_fares(refs, currency)
    cost_each = sum(fare.adult_each_minor or 0 for fare in fares)
    selling = sell(cost_each, adjust, summed_base([fare.adult_base_each_minor for fare in fares]))
    share = sf_search_share(request.adults)
    if selling is not None:
        view.selling_price = FlightMoney(amount_minor=selling + share, currency=currency)
        counts = passenger_counts(request)
        per_leg = [sooperfare_cost_each(fare, counts) for fare in fares]
        bases_per_leg = [sooperfare_base_each(fare, counts) for fare in fares]
        kinds = {kind for kind, _ in counts}
        if all(kinds <= set(costs) for costs in per_leg):
            summed = {kind: sum(costs[kind] for costs in per_leg) for kind in kinds}
            bases = {kind: sum(base[kind] for base in bases_per_leg) for kind in kinds if all(kind in base for base in bases_per_leg)}
            _set_total(view, selling_by_type(counts, summed, share, adjust, bases), currency, bases)  # type: ignore[arg-type]
            _set_saving(view, counts, summed, share, adjust, bases)  # type: ignore[arg-type]
        # Each flight's part of the price, so a page can show a fare per direction (LHE-KHI on its own).
        adults = _leg_parts(view.selling_price.amount_minor, [_with_percent_markup(fare.adult_each_minor or 0) for fare in fares[1:]])
        totals = None
        if view.total_price is not None:
            totals = _leg_parts(view.total_price.amount_minor, [sum(number * _with_percent_markup(costs[kind]) for kind, number in counts)
                                                                for costs in per_leg[1:]])
        if adults:
            for leg, part in zip(view.legs, adults):
                leg.selling_price = FlightMoney(amount_minor=part, currency=currency)
            if totals:
                for leg, part in zip(view.legs, totals):
                    leg.total_price = FlightMoney(amount_minor=part, currency=currency)
    if viewer.visibility.cost_and_margin:
        view.supplier_cost = FlightMoney(amount_minor=cost_each, currency=currency)
    if viewer.visibility.supplier_names:
        view.supplier = sooperfare.NAME
    return view


def _price_key(fare: ItineraryFareView) -> tuple[bool, int]:
    price = fare.total_price or fare.selling_price
    return (price is None, price.amount_minor if price else 0)


def _sf_itineraries(session: SearchSession, results: list[sf_normalize.Result], viewer: BackOfficeUser) -> list[ItineraryView]:
    """Multi-city: each SooperFare option is flights sold together, one per searched flight, priced as the sum of its
    flights' fares (read live 8 December 2026: SooperFare's own site adds the legs of one option, e.g. Qatar 2 x 141,866
    = 283,732). The same flights in several options are one itinerary with every option's prices (cheapest first);
    booking finds the option again by its flights, fares and prices (sf_price_selection).
    Round trip: the same, with the outbound and the return of one option (direction outbound / return, no leg), so the
    price shown is SooperFare's price for that pair (LHE-CDG-LHE Qatar 8 December 2026: Rs 283,732, not the 289,727 of
    the cheapest outbound and return fares added from different options)."""
    request = session.request
    round_trip = request.return_date is not None and not request.legs
    by_flights: dict[tuple, tuple[ItineraryView, set]] = {}
    for result in results:
        for option in result.options:
            key = (result.provider, tuple(flight.signature for flight in option.flights))
            itinerary, seen = by_flights.get(key) or (None, set())
            leg_ids: dict[tuple[int, str], str] = {}  # one fare ID per flight and fare of this option, in every combination
            for fares in _combinations(option.flights):
                same = tuple((fare.signature, fare.adult_each_minor) for fare in fares)
                if same in seen:
                    continue
                seen.add(same)
                refs, fare_ids = [], []
                for number, (flight, fare) in enumerate(zip(option.flights, fares), start=1):
                    known = leg_ids.get((number, fare.ref_id))
                    if known is not None:
                        refs.append(session.fares[known])
                        fare_ids.append(known)
                        continue
                    fare_id = leg_ids[(number, fare.ref_id)] = secrets.token_urlsafe(12)
                    each = fare.adult_each_minor
                    direction = ("outbound" if number == 1 else "return") if round_trip else "outbound"
                    leg = 0 if round_trip else number
                    session.fares[fare_id] = FareRef(
                        direction, f"{flight.origin}{flight.destination}", flight.signature, fare.name, "",
                        normalize.Amount(Decimal(each) / 100, fare.currency) if each is not None else None,
                        _sf_segment(direction, flight, fare, leg=leg), provider=SOOPERFARE,
                        sf=SfRef(result.provider, flight.signature, fare.signature), channel=session.channel, leg=leg, agency_id=session.agency_id,
                        adult_base_minor=fare.adult_base_each_minor,
                    )
                    refs.append(session.fares[fare_id])
                    fare_ids.append(fare_id)
                fare_view = _itinerary_fare(refs, fares, fare_ids, viewer, request)
                if itinerary is None:
                    itinerary = ItineraryView(id=secrets.token_urlsafe(9), fares=[], flights=[FlightView(
                        id=secrets.token_urlsafe(9), airline_code=sf_card_airline(flight)[0], airline_name=sf_card_airline(flight)[1],
                        flight_number=flight.flight_number, departure_local=flight.departure_local, arrival_local=flight.arrival_local,
                        duration_minutes=flight.duration_minutes, stops=flight.stops, stop_cities=flight.stop_cities,
                        segments=segment_views(flight.segments), fares=[]) for flight in option.flights])
                itinerary.fares.append(fare_view)
            if itinerary is not None:
                itinerary.fares.sort(key=_price_key)
                by_flights[key] = (itinerary, seen)
    itineraries = [itinerary for itinerary, _ in by_flights.values() if itinerary.fares]
    return sorted(itineraries, key=lambda item: (_price_key(item.fares[0]), item.flights[0].departure_local or ""))


KYTE = kyte.NAME
#: The Kyte part of a search stops waiting after this (it fans out to every airline it searches).
KYTE_SEARCH_SECONDS = 25
KYTE_CABINS = {"economy": "economy", "premium_economy": "premiumEconomy", "business": "business", "first": "first"}
#: Kyte needs an age for children and infants (else they're priced as adults): a typical age per type.
KYTE_AGES = {"CHD": 8, "INF": 1}


def kyte_shop_body(request: FlightSearchRequest) -> dict:
    journeys = [{"departureAirport": request.origin, "arrivalAirport": request.destination, "date": {"main": request.departure_date.isoformat()}}]
    if request.return_date:
        journeys.append({"departureAirport": request.destination, "arrivalAirport": request.origin, "date": {"main": request.return_date.isoformat()}})
    passengers = ([{} for _ in range(request.adults)] + [{"age": KYTE_AGES["CHD"]} for _ in range(request.children)]
                  + [{"age": KYTE_AGES["INF"]} for _ in range(request.infants)])
    return {"journeys": journeys, "passengers": passengers, "cabinType": KYTE_CABINS.get(request.cabin, "economy"),
            "flexibility": "lowest", "fareType": "public", "exactMatch": False, "nonStopFlight": False,
            # Return trips: one offer per direction, so each fits the outbound / return lists (split offers).
            "splitOffer": request.return_date is not None, "originCurrency": False}


async def kyte_results(request: FlightSearchRequest, factory=None) -> tuple[list[ky_normalize.Flight], str]:
    """Kyte's flights for this search and the shopping flow's transaction id (kept for the offer-details call)."""
    client = (factory or kyte.configured_client)()
    transaction_id = kyte.new_transaction_id()
    data = await client.shop(kyte_shop_body(request), transaction_id=transaction_id)
    errors = ky_normalize.search_errors(data)
    if errors:
        logger.info("Kyte search answered with errors", extra={"codes": errors[:5]})
    return ky_normalize.parse_shop(data, request.origin, request.destination, two_way=request.return_date is not None), transaction_id


def _ky_segment(flight: ky_normalize.Flight, fare: ky_normalize.Fare) -> dict:
    return {
        "direction": flight.direction, "origin": flight.origin, "destination": flight.destination,
        "airline_code": flight.airline_code, "airline_name": flight.airline_name, "flight_number": flight.flight_number,
        "departure_local": flight.departure_local, "arrival_local": flight.arrival_local,
        "duration_minutes": flight.duration_minutes, "stops": flight.stops, "stop_cities": list(flight.stop_cities),
        "fare_name": fare.name, "baggage": fare.baggage.short(), "baggage_parts": baggage.to_dict(fare.baggage), "meal": None,
        "operating_codes": sorted({s["operating"] for s in flight.segments if s.get("operating")}),
        **_cabin(flight.segments, fare.cabin),
        **_layovers(flight.segments),
    }


def _ky_fare_view(fare_id: str, fare: ky_normalize.Fare, viewer: BackOfficeUser, counts: list[tuple[str, int]],
                  ref: "FareRef | None" = None) -> FareView:
    # Kyte fares are requests (staff confirm and book) unless this viewer can hold them (can_book).
    view = FareView(id=fare_id, name=fare.name, baggage=fare.baggage.short(), baggage_detail=fare.baggage.detail(),
                    booking_mode="hold" if can_book(viewer, KYTE) else "request")
    each = fare.adult_each_minor
    if each is not None:
        adjust = pricing_rules.for_fare(ref, fare.currency) if ref else pricing_rules.NO_RULE
        selling = sell(each, adjust)
        if selling is not None:
            view.selling_price = FlightMoney(amount_minor=selling, currency=fare.currency)
            if all(kind in fare.each for kind, number in counts if number):
                _set_total(view, selling_by_type(counts, dict(fare.each), adjust_minor=adjust), fare.currency)
                _set_saving(view, counts, dict(fare.each), adjust_minor=adjust)
        if viewer.visibility.cost_and_margin:
            view.supplier_cost = FlightMoney(amount_minor=each, currency=fare.currency)
    if viewer.visibility.supplier_names:
        view.supplier = kyte.NAME
    return view


def _add_kyte(session: SearchSession, flights: list[ky_normalize.Flight], transaction_id: str, viewer: BackOfficeUser,
              flights_by_direction: dict[str, list[tuple[str, FlightView]]]) -> None:
    counts = passenger_counts(session.request)
    for flight in flights:
        fare_views = []
        for fare in flight.fares:
            fare_id = secrets.token_urlsafe(12)
            each = fare.adult_each_minor
            session.fares[fare_id] = FareRef(
                flight.direction, f"{flight.origin}{flight.destination}", flight.signature, fare.name, "",
                normalize.Amount(Decimal(each) / 100, fare.currency) if each is not None else None,
                _ky_segment(flight, fare), provider=KYTE,
                ky=KyRef(fare.offer_id, transaction_id, fare.currency, tuple(sorted(fare.each.items())), fare.total_minor, fare.passengers),
                channel=session.channel, agency_id=session.agency_id,
            )
            fare_views.append(_ky_fare_view(fare_id, fare, viewer, counts, session.fares[fare_id]))
        flights_by_direction[flight.direction].append((flight.departure_local or "", FlightView(
            id=secrets.token_urlsafe(9), airline_code=flight.airline_code, airline_name=flight.airline_name,
            flight_number=flight.flight_number, departure_local=flight.departure_local, arrival_local=flight.arrival_local,
            duration_minutes=flight.duration_minutes, stops=flight.stops, stop_cities=flight.stop_cities,
            segments=segment_views(flight.segments), fares=fare_views,
        )))


HITIT = hitit.NAME
#: The Hitit part of a search stops waiting after this.
HITIT_SEARCH_SECONDS = 30


def hitit_searchable(request: FlightSearchRequest) -> bool:
    """One-way economy only for now: a round trip is priced by PIA as one fare for both directions, which the
    outbound / return lists can't show yet; other cabins wait for Hitit to confirm their codes."""
    return request.return_date is None and request.cabin in ht_normalize.CABINS


def hitit_envelope(request: FlightSearchRequest) -> bytes:
    return ht_normalize.air_shopping_envelope(
        [(request.origin, request.destination, request.departure_date)],
        {"ADT": request.adults, "CHD": request.children, "INF": request.infants},
        agency=hitit.agency_id(), currency=request.currency or "PKR", cabin=ht_normalize.CABINS[request.cabin])


async def hitit_results(request: FlightSearchRequest, factory=None) -> tuple[list[ht_normalize.Flight], str]:
    """PIA's flights for this one-way search and the shopping response id (OrderCreate needs it)."""
    client = (factory or hitit.configured_client)()
    shopping = ht_normalize.parse_shopping(await client.air_shopping(hitit_envelope(request)))
    if shopping.errors:
        logger.info("Hitit search answered with errors", extra={"codes": list(shopping.errors[:5])})
    return ht_normalize.one_way_flights(shopping, request.origin, request.destination), shopping.response_id or ""


def ht_flight_key(flight: ht_normalize.Flight) -> str:
    return "|".join(f"{s.get('flight_number')}@{s.get('departs_at')}" for s in flight.segments)


def _ht_segment(flight: ht_normalize.Flight, fare: ht_normalize.Fare) -> dict:
    return {
        "direction": flight.direction, "origin": flight.origin, "destination": flight.destination,
        "airline_code": flight.airline_code, "airline_name": flight.airline_name, "flight_number": flight.flight_number,
        "departure_local": flight.departure_local, "arrival_local": flight.arrival_local,
        "duration_minutes": flight.duration_minutes, "stops": flight.stops, "stop_cities": list(flight.stop_cities),
        "fare_name": fare.name, "baggage": fare.baggage.short(), "baggage_parts": baggage.to_dict(fare.baggage), "meal": None,
        "operating_codes": sorted({s["operating"] for s in flight.segments if s.get("operating")}),
        **_layovers(flight.segments),
    }


def _ht_fare_view(fare_id: str, fare: ht_normalize.Fare, viewer: BackOfficeUser, counts: list[tuple[str, int]],
                  ref: "FareRef | None" = None) -> FareView:
    # PIA (Hitit) fares are requests (staff confirm and book) until Hitit booking is built.
    view = FareView(id=fare_id, name=fare.name, baggage=fare.baggage.short(), baggage_detail=fare.baggage.detail(), booking_mode="request")
    each = fare.adult_each_minor
    if each is not None:
        adjust = pricing_rules.for_fare(ref, fare.currency) if ref else pricing_rules.NO_RULE
        selling = sell(each, adjust)
        if selling is not None:
            view.selling_price = FlightMoney(amount_minor=selling, currency=fare.currency)
            if all(kind in fare.each for kind, number in counts if number):
                _set_total(view, selling_by_type(counts, dict(fare.each), adjust_minor=adjust), fare.currency)
                _set_saving(view, counts, dict(fare.each), adjust_minor=adjust)
        if viewer.visibility.cost_and_margin:
            view.supplier_cost = FlightMoney(amount_minor=each, currency=fare.currency)
    if viewer.visibility.supplier_names:
        view.supplier = hitit.NAME
    return view


def _ht_ref(flight: ht_normalize.Flight, fare: ht_normalize.Fare, response_id: str) -> HtRef:
    return HtRef(fare.offer_id, response_id, fare.currency, tuple(sorted(fare.each.items())), fare.total_minor, fare.passengers,
                 ht_flight_key(flight), fare.fare_basis)


def _add_hitit(session: SearchSession, flights: list[ht_normalize.Flight], response_id: str, viewer: BackOfficeUser,
               flights_by_direction: dict[str, list[tuple[str, FlightView]]]) -> None:
    counts = passenger_counts(session.request)
    for flight in flights:
        fare_views = []
        for fare in flight.fares:
            fare_id = secrets.token_urlsafe(12)
            each = fare.adult_each_minor
            session.fares[fare_id] = FareRef(
                flight.direction, f"{flight.origin}{flight.destination}", flight.signature, fare.name, "",
                normalize.Amount(Decimal(each) / 100, fare.currency) if each is not None else None,
                _ht_segment(flight, fare), provider=HITIT, ht=_ht_ref(flight, fare, response_id), channel=session.channel,
                agency_id=session.agency_id,
            )
            fare_views.append(_ht_fare_view(fare_id, fare, viewer, counts, session.fares[fare_id]))
        flights_by_direction[flight.direction].append((flight.departure_local or "", FlightView(
            id=secrets.token_urlsafe(9), airline_code=flight.airline_code, airline_name=flight.airline_name,
            flight_number=flight.flight_number, departure_local=flight.departure_local, arrival_local=flight.arrival_local,
            duration_minutes=flight.duration_minutes, stops=flight.stops, stop_cities=flight.stop_cities,
            segments=segment_views(flight.segments), fares=fare_views,
        )))


def _error_code(error: BaseException) -> str:
    return "timeout" if isinstance(error, TimeoutError) else str(getattr(error, "error_code", type(error).__name__))


_NON_REFUNDABLE = re.compile(r"non[\s-]?refundable|not refundable|no refund", re.I)
#: "Refundable", or a rule stating what a refund or cancellation costs (the website's src/lib/fare-refund.ts).
_REFUNDABLE = re.compile(r"refundable|\brefund:\s*[A-Z]{3}\s*\d|\bcancellation\b[^;]*\bis (?:allowed|permitted)\b|\bhours before flight departure\.?: Rs \d", re.I)


def refund_status(flag: bool | None, text: str | None) -> bool | None:
    """Refundable or not, read only from what the fare data says; None when it doesn't say."""
    if flag is False or _NON_REFUNDABLE.search(text or ""):
        return False
    return True if flag is True or _REFUNDABLE.search(text or "") else None


def _keep_refundability(session: SearchSession, flights_by_direction: dict, itineraries: list) -> None:
    """Note on each fare of the session whether the search showed it as refundable."""
    shown = [(fare.id, fare) for items in flights_by_direction.values() for _, flight in items for fare in flight.fares]
    shown += [(fare_id, leg) for itinerary in itineraries for fare in itinerary.fares for fare_id, leg in zip(fare.fare_ids, fare.legs)]
    for fare_id, fare in shown:
        ref, status = session.fares.get(fare_id), refund_status(fare.refundable, fare.refund)
        if ref is not None and status is not None:
            session.fares[fare_id] = replace(ref, refundable=status)


async def search(request: FlightSearchRequest, viewer: BackOfficeUser, client_factory=None, sooperfare_factory=None,
                 kyte_factory=None, hitit_factory=None, include_test: bool = False) -> FlightSearchView:
    """Southair and SooperFare in parallel (D24): results merged by direction; a provider that fails doesn't hide the
    other's results ("Some results may be missing" then). SooperFare is searched only when configured.
    include_test: the signed-in search screen also gets the Travelian Test fares (travelian#380); the website, partners,
    quotations and the fare calendar never do."""
    session = SearchSession(id=secrets.token_urlsafe(16), user_id=viewer.user_id, request=request, nld="", expires_at=0,
                            channel=pricing_rules.channel_for(viewer.role), agency_id=pricing_agency_of(viewer))
    stored = await suppliers.current()  # Integrations: a supplier turned off isn't searched
    # Issue 377: a Testing provider (Kyte, Hitit by default) is searched for Super Admin and Admin only.
    on = {code: stored.get(code, {}).get("enabled", True) and suppliers.visible_to(code, viewer) for code in ("southair", "sooperfare", KYTE, HITIT)}
    multi_city = request.multi_city
    use_southair = on["southair"] and not multi_city  # Southair has no multi-city search
    use_sooperfare = on["sooperfare"] and (sooperfare.configured() or sooperfare_factory is not None)
    tasks: dict[str, Awaitable] = {}
    if use_southair:
        tasks["southair"] = _southair_part(request, client_factory)
    if use_sooperfare:
        tasks["sooperfare"] = asyncio.wait_for(sooperfare_results(request, sooperfare_factory), SOOPERFARE_SEARCH_SECONDS)
    # Website searches see Kyte only with KYTE_PUBLIC_ENABLED (sandbox fares are never shown to customers).
    use_kyte = on[KYTE] and not multi_city and (kyte_factory is not None or (kyte.configured() and (viewer.role != "website" or settings.kyte_public_enabled)))
    if use_kyte:
        tasks[KYTE] = asyncio.wait_for(kyte_results(request, kyte_factory), KYTE_SEARCH_SECONDS)
    # PIA through Hitit: back-office searches only unless HITIT_PUBLIC_ENABLED; one-way economy for now.
    use_hitit = (on[HITIT] and not multi_city and hitit_searchable(request)
                 and (hitit_factory is not None or (hitit.configured() and (viewer.role != "website" or settings.hitit_public_enabled))))
    if use_hitit:
        tasks[HITIT] = asyncio.wait_for(hitit_results(request, hitit_factory), HITIT_SEARCH_SECONDS)
    outcomes = dict(zip(tasks, await asyncio.gather(*tasks.values(), return_exceptions=True)))
    for code, outcome in outcomes.items():
        if not isinstance(outcome, SouthairNotConfigured):
            failed = isinstance(outcome, BaseException)
            suppliers.record(code, not failed, _error_code(outcome) if failed else None)

    # The results are ready: the validity counts from here. Kyte is the one supplier whose search says how long a fare is good.
    kyte_answer = outcomes.get(KYTE)
    session.expires_at = search_expires_at(tuple(fare.expiration for flight in kyte_answer[0] for fare in flight.fares)
                                           if isinstance(kyte_answer, tuple) else ())
    expires_at = datetime.fromtimestamp(session.expires_at, timezone.utc)

    providers: list[ProviderStatus] = []
    flights_by_direction: dict[str, list[tuple[str, FlightView]]] = {"outbound": [], "return": []}
    itineraries: list[ItineraryView] = []
    ranks: dict[int, int] = {}  # flights at the same time: the supplier higher up in Integrations is listed first

    def ranked(code: str) -> None:
        place = suppliers.rank(code, stored)
        for items in flights_by_direction.values():
            for _, item in items:
                ranks.setdefault(id(item), place)

    southair = outcomes.get("southair")
    if not use_southair:
        pass
    elif isinstance(southair, SouthairNotConfigured):
        providers.append(ProviderStatus(name=NAME, status="not_configured"))
    elif isinstance(southair, BaseException):
        logger.warning("Flight search failed", extra={"error_code": getattr(southair, "error_code", type(southair).__name__)})
        providers.append(ProviderStatus(name=NAME, status="failed"))
    else:
        nld, legs, currency = southair
        session.nld = nld
        for leg in legs:
            direction = "outbound" if leg.origin == request.origin else "return"
            for flight in leg.flights:
                fare_views = []
                for fare in flight.fares:
                    fare_id = secrets.token_urlsafe(12)
                    session.fares[fare_id] = FareRef(direction, leg.route_key, flight.key, fare.code, fare.fare_hash, fare.adult_total,
                                                     segment(direction, leg, flight, fare), channel=session.channel,
                                                     agency_id=session.agency_id)
                    fare_views.append(_fare_view(fare_id, fare, viewer, currency, passenger_counts(request), session.fares[fare_id]))
                flights_by_direction[direction].append((flight.departure_local or "", FlightView(
                    id=secrets.token_urlsafe(9), airline_code=flight.airline_code, airline_name=flight.airline_name,
                    flight_number=flight.flight_number, departure_local=flight.departure_local, arrival_local=flight.arrival_local,
                    duration_minutes=flight.duration_minutes, stops=flight.stops, stop_cities=flight.stop_cities,
                    segments=segment_views(flight.segments), fares=fare_views,
                )))
        providers.append(ProviderStatus(name=NAME, status="responded"))
        ranked("southair")
    if use_sooperfare:
        sf = outcomes["sooperfare"]
        if isinstance(sf, BaseException):
            logger.warning("SooperFare search failed", extra={"error_code": getattr(sf, "error_code", type(sf).__name__)})
            providers.append(ProviderStatus(name=sooperfare.NAME, status="failed"))
        else:
            if multi_city or request.return_date:  # priced per option: the flights SooperFare sells together
                itineraries.extend(_sf_itineraries(session, sf, viewer))
            else:
                _add_sooperfare(session, sf, viewer, flights_by_direction)
            providers.append(ProviderStatus(name=sooperfare.NAME, status="responded"))
            ranked("sooperfare")
    if use_kyte:
        ky = outcomes[KYTE]
        if isinstance(ky, BaseException):
            logger.warning("Kyte search failed", extra={"error_code": getattr(ky, "error_code", type(ky).__name__)})
            providers.append(ProviderStatus(name=kyte.NAME, status="failed", testing=suppliers.marked_testing(KYTE, viewer) or None))
        else:
            ky_flights, transaction_id = ky
            _add_kyte(session, ky_flights, transaction_id, viewer, flights_by_direction)
            providers.append(ProviderStatus(name=kyte.NAME, status="responded", testing=suppliers.marked_testing(KYTE, viewer) or None))
            ranked(KYTE)
    if use_hitit:
        ht = outcomes[HITIT]
        if isinstance(ht, BaseException):
            logger.warning("Hitit search failed", extra={"error_code": getattr(ht, "error_code", type(ht).__name__)})
            providers.append(ProviderStatus(name=hitit.NAME, status="failed", testing=suppliers.marked_testing(HITIT, viewer) or None))
        else:
            ht_flights, response_id = ht
            _add_hitit(session, ht_flights, response_id, viewer, flights_by_direction)
            providers.append(ProviderStatus(name=hitit.NAME, status="responded", testing=suppliers.marked_testing(HITIT, viewer) or None))
            ranked(HITIT)

    if include_test and await travelian_test.available(viewer):
        travelian_test.add_to_search(session, viewer, flights_by_direction, itineraries)
        providers.append(ProviderStatus(name=TEST_PROVIDER, status="responded",
                                        testing=suppliers.marked_testing(TEST_PROVIDER, viewer) or None))
    if suppliers.pkr_only(viewer):
        _keep_pkr_only(session, flights_by_direction, itineraries)
    _keep_refundability(session, flights_by_direction, itineraries)
    for _, flight_view in (item for items in flights_by_direction.values() for item in items):
        for fare_view in flight_view.fares:
            ref = session.fares.get(fare_view.id)
            if ref is not None and ref.provider != TEST_PROVIDER and restricted_airlines.segment_restricted(ref.segment):
                fare_view.booking_mode = "request"
            if ref is not None and suppliers.marked_testing(ref.provider, viewer):
                fare_view.testing = True
    for itinerary in itineraries:
        for fare in itinerary.fares:
            ref = session.fares.get(fare.fare_ids[0]) if fare.fare_ids else None
            if ref is not None and suppliers.marked_testing(ref.provider, viewer):
                fare.testing = True
    if not any(flights_by_direction.values()) and not itineraries and not any(p.status == "responded" for p in providers):
        return _unavailable(session, expires_at, providers, viewer)
    journeys = []
    for direction, origin, destination in (("outbound", request.origin, request.destination), ("return", request.destination, request.origin)):
        if multi_city or (direction == "return" and not request.return_date):
            continue
        flights = [view for _, view in sorted(flights_by_direction[direction],  # test fares first (travelian#380)
                                              key=lambda item: (not any(f.test for f in item[1].fares), item[0], ranks.get(id(item[1]), 0)))]
        journeys.append(JourneyView(direction=direction, origin=origin, destination=destination, flights=flights))
    if not isinstance(viewer, PartnerViewer):  # partners can't reprice: nothing to keep, and staff searches stay
        _store(session)
    partial = any(p.status == "failed" for p in providers) and any(p.status == "responded" for p in providers)
    view = FlightSearchView(search_id=session.id, expires_at=expires_at, status="complete", journeys=journeys,
                            itineraries=itineraries if multi_city or request.return_date else None,
                            notice=MISSING_NOTICE if partial else None)
    if viewer.visibility.supplier_names:
        view.providers = providers
    return view


def _ref_currency(ref: FareRef | None, *money: FlightMoney | None) -> str | None:
    """The currency a fare is priced in: its shown price, else what the supplier sent. None when unknown."""
    for amount in money:
        if amount is not None:
            return amount.currency
    if ref is None:
        return None
    for own in (ref.ky, ref.ht):
        if own is not None:
            return own.currency
    return ref.adult_total.currency if ref.adult_total and ref.adult_total.currency else None


def _keep_pkr_only(session: SearchSession, flights_by_direction: dict, itineraries: list) -> None:
    """Issue 377: agencies and the website see fares priced in PKR only. A fare in another currency is dropped (no
    conversion), with its flight when nothing is left, and can't be priced or booked later from this search."""
    def allowed(fare_id: str, *money: FlightMoney | None) -> bool:
        return suppliers.currency_allowed(_ref_currency(session.fares.get(fare_id), *money), "agency_owner")

    for direction, items in flights_by_direction.items():
        kept = []
        for key, flight in items:
            flight.fares = [fare for fare in flight.fares if allowed(fare.id, fare.total_price, fare.selling_price)]
            if flight.fares:
                kept.append((key, flight))
        flights_by_direction[direction] = kept
    for itinerary in itineraries:
        itinerary.fares = [f for f in itinerary.fares if all(allowed(i, f.total_price, f.selling_price) for i in f.fare_ids)]
    itineraries[:] = [itinerary for itinerary in itineraries if itinerary.fares]
    shown = {fare.id for items in flights_by_direction.values() for _, flight in items for fare in flight.fares}
    shown |= {i for itinerary in itineraries for fare in itinerary.fares for i in fare.fare_ids}
    for fare_id in [fare_id for fare_id in session.fares if fare_id not in shown]:
        del session.fares[fare_id]


FARE_GONE = "That fare isn't available any more. Search again."


def _sellable_to(viewer: BackOfficeUser, provider: str, *currencies: str | None) -> bool:
    """Issue 377: whether this viewer may price or book a fare of this provider and currency (Testing provider: Super Admin
    and Admin only; agencies and the website: PKR only). Used at reprice, hold and request, so an old link can't get around it."""
    return suppliers.visible_to(provider, viewer) and all(suppliers.currency_allowed(currency, viewer) for currency in currencies)


def _unavailable(session: SearchSession, expires_at: datetime, providers: list[ProviderStatus], viewer: BackOfficeUser) -> FlightSearchView:
    # No results at all: not "some results may be missing" (D24 is for partial results).
    view = FlightSearchView(search_id=session.id, expires_at=expires_at, status="unavailable", journeys=[])
    if viewer.visibility.supplier_names:
        view.providers = providers
    return view


# ---------- reprice (step d) ----------

QUOTE_TTL_SECONDS = 10 * 60
_quotes: OrderedDict[str, "Quote"] = OrderedDict()


class RepriceError(Exception):
    """code: stable reason for clients (fare_gone, search_expired, adults_only, no_selling_price,
    not_confirmed, change_too_large, invalid_selection); message: the sentence to show."""

    def __init__(self, status: int, message: str, code: str = "not_confirmed"):
        super().__init__(message)
        self.status = status
        self.message = message
        self.code = code


@dataclass
class Quote:
    id: str
    user_id: str
    request: FlightSearchRequest
    nld: str
    refs: list[FareRef]
    currency: str
    supplier_total_minor: int
    selling_total_minor: int
    passengers: list[tuple[str, int, int, int]]  # (type, count, supplier_each_minor, selling_each_minor)
    expires_at: float
    price_changed: bool = False
    old_total_minor: int | None = None  # selling total at the search prices, when known
    provider: str = "southair"
    #: SooperFare: what its reservation needs (search and option refs, passenger slots, platform fee). Server side only.
    supplier_context: dict | None = None
    #: The airline's base fare for all travelers, when the supplier sent it (travelian#422: kept on the booking for the print).
    base_total_minor: int | None = None
    #: What the pricing rules took off the selling total (a negative rule), when they did.
    discount_minor: int | None = None

    def fare_breakdown(self, context: dict | None = None) -> dict[str, int]:
        """What the booking keeps (bookings.fare_breakdown, gateway#102): only what the pricing and the supplier gave.
        searched_minor is the selling total at the search prices (unknown with children or infants). The supplier_* parts
        are the supplier's own, for all travelers, from `context` (the price check at the hold) or this quote's."""
        parts = (context if context is not None else self.supplier_context or {}).get("parts") or {}
        values = {"booked_minor": self.selling_total_minor, "searched_minor": self.old_total_minor,
                  "base_fare_minor": self.base_total_minor, "discount_minor": self.discount_minor,
                  **{f"supplier_{name}_minor": amount for name, amount in parts.items()}}
        return {key: value for key, value in values.items() if value is not None}


def get_quote(quote_id: str, user_id: str) -> Quote | None:
    quote = _quotes.get(quote_id)
    if quote is None or quote.user_id != user_id or quote.expires_at <= _now():
        return None
    return quote


def _store_quote(quote: Quote) -> None:
    now = _now()
    for key in [key for key, value in _quotes.items() if value.expires_at <= now]:
        del _quotes[key]
    _quotes[quote.id] = quote
    while len(_quotes) > MAX_SESSIONS:
        _quotes.popitem(last=False)


def _selected_refs(session: SearchSession, fare_ids: list[str]) -> list[FareRef]:
    refs = [session.fares.get(fare_id) for fare_id in fare_ids]
    if any(ref is None for ref in refs):
        raise RepriceError(404, "That fare isn't part of this search. Search again.", code="invalid_selection")
    if session.request.legs:
        if [ref.leg for ref in refs] != list(range(1, len(session.request.legs) + 1)):  # type: ignore[union-attr]
            raise RepriceError(422, "Choose one fare for every flight of the trip.", code="invalid_selection")
        if len({ref.provider for ref in refs}) != 1 or len({ref.sf.provider_id for ref in refs if ref.sf}) > 1:  # type: ignore[union-attr]
            raise RepriceError(422, "Choose the fares of one itinerary.", code="invalid_selection")
        return refs  # type: ignore[return-value]
    directions = [ref.direction for ref in refs]
    expected = ["outbound", "return"] if session.request.return_date else ["outbound"]
    if directions != expected:
        raise RepriceError(422, "Choose one outbound fare" + (" and one return fare." if session.request.return_date else "."), code="invalid_selection")
    if len({ref.provider for ref in refs}) != 1 or len({ref.sf.provider_id for ref in refs if ref.sf}) > 1:  # type: ignore[union-attr]
        raise RepriceError(422, "Choose the outbound and return fares from the same airline.", code="invalid_selection")
    return refs  # type: ignore[return-value]


async def sf_price_selection(request: FlightSearchRequest, wanted: list[FareRef], factory=None) -> tuple[list[FareRef], str, list[tuple[str, int, int]], dict]:
    """SooperFare: repeat the search for that airline, find the same flights (one bookable option holding all of them)
    and fares, and quote them. Returns (fresh refs, currency, [(pax type, count, supplier cost each)], reservation context).
    Each type's total must split evenly per passenger; otherwise the fare is refused rather than guessed."""
    client = (factory or sooperfare.SooperfareClient)()
    provider_id = wanted[0].sf.provider_id  # type: ignore[union-attr]
    results = await sooperfare_results(request, lambda: client, provider_ids=[provider_id])
    signatures = [ref.sf.flight_signature for ref in wanted]  # type: ignore[union-attr]
    candidates = []
    for result in results:
        for option in result.options:
            if [flight.signature for flight in option.flights] != signatures:
                continue
            fares = [next((fare for fare in flight.fares if fare.signature == ref.sf.fare_signature), None)  # type: ignore[union-attr]
                     for flight, ref in zip(option.flights, wanted)]
            if any(fare is None for fare in fares):
                continue
            candidates.append((result, option, fares))
    # SooperFare can send the same flights and fare signature in several options at different prices (_add_sooperfare):
    # the copy at the chosen price, else (the price moved) the cheapest.
    chosen = [to_minor(ref.adult_total.value) if ref.adult_total else None for ref in wanted]
    candidates.sort(key=lambda item: ([fare.adult_each_minor for fare in item[2]] != chosen,
                                      sum(fare.adult_each_minor or 0 for fare in item[2])))
    for result, option, fares in candidates[:1]:
        answer = await client.quote(result.search_ref_id, [(option.ref_id, flight.ref_id, fare.ref_id)  # type: ignore[union-attr]
                                                           for flight, fare in zip(option.flights, fares)])
        quote = sf_normalize.parse_quote(answer)
        if quote is None:
            raise RepriceError(502, "The supplier's price couldn't be read. Search again.")
        if quote.fare_signatures != [fare.signature for fare in fares]:  # type: ignore[union-attr]
            raise RepriceError(409, "This fare is no longer available. Search again and choose another fare.", code="fare_gone")
        counts = [("ADT", request.adults), ("CHD", request.children), ("INF", request.infants)]
        priced = []
        for kind, number in counts:
            if not number:
                continue
            count, total = quote.per_type.get(kind, (0, 0))
            if count != number or total % number:
                raise RepriceError(422, "This fare can't be priced for these passengers. Search again.", code="adults_only")
            priced.append((kind, number, total // number))
        fresh = [replace(ref, adult_total=normalize.Amount(Decimal(fare.adult_each_minor) / 100, fare.currency)  # type: ignore[union-attr]
                         if fare.adult_each_minor is not None else None,  # type: ignore[union-attr]
                         segment=_sf_segment(ref.direction, flight, fare, leg=ref.leg),  # type: ignore[arg-type]
                         adult_base_minor=fare.adult_base_each_minor)  # type: ignore[union-attr]
                 for ref, flight, fare in zip(wanted, option.flights, fares)]
        context = {"provider_id": provider_id, "search_ref_id": result.search_ref_id, "option_ref_id": option.ref_id,
                   "passengers": [{"ref_id": p.ref_id, "type": p.kind, "required_fields": list(p.required_fields)} for p in quote.passengers],
                   "passport_required": quote.passport_required, "platform_fee_minor": quote.platform_fee_minor,
                   # The base fare per passenger of each type, for a pricing rule on the base fare (none sent: the total).
                   "base_each": sooperfare_base_each(quote, [(kind, number) for kind, number, _ in priced]),
                   "parts": quote.parts}
        return fresh, quote.currency, priced, context
    raise RepriceError(409, "This fare is no longer available. Search again and choose another fare.", code="fare_gone")


async def ky_price_selection(request: FlightSearchRequest, wanted: list[FareRef], factory=None) -> tuple[list[FareRef], str, list[tuple[str, int, int]], dict]:
    """Kyte: Offer Details for the chosen offers (one per direction) confirms each offer's current total. The per-type
    prices from the search are used only when the offer totals still match them exactly; a changed price is refused
    (search again) rather than split by guesswork."""
    client = (factory or kyte.configured_client)()
    refs = [ref.ky for ref in wanted]
    answer = await client.offer_details([ref.offer_id for ref in refs], transaction_id=refs[0].transaction_id)  # type: ignore[union-attr]
    currencies = set()
    for ref in refs:
        current = ky_normalize.offer_details_total(answer, ref.offer_id)  # type: ignore[union-attr]
        if current is None:
            raise RepriceError(409, "This fare is no longer available. Search again and choose another fare.", code="fare_gone")
        total, currency = current
        if total != ref.total_minor or currency != ref.currency:  # type: ignore[union-attr]
            raise RepriceError(409, "The airline changed this fare's price. Search again to see the new price.", code="fare_gone")
        currencies.add(currency)
    if len(currencies) != 1:
        raise RepriceError(502, "The supplier's fare currency is unclear. This fare can't be confirmed.")
    counts = [("ADT", request.adults), ("CHD", request.children), ("INF", request.infants)]
    priced = []
    for kind, number in counts:
        if not number:
            continue
        each = [dict(ref.each).get(kind) for ref in refs]  # type: ignore[union-attr]
        if any(price is None for price in each):
            raise RepriceError(422, "This fare can't be priced for these passengers. Search again.", code="adults_only")
        priced.append((kind, number, sum(each)))  # type: ignore[arg-type]
    return wanted, currencies.pop(), priced, {"offer_ids": [ref.offer_id for ref in refs], "transaction_id": refs[0].transaction_id}  # type: ignore[union-attr]


async def ht_price_selection(request: FlightSearchRequest, wanted: list[FareRef], factory=None) -> tuple[list[FareRef], str, list[tuple[str, int, int]], dict]:
    """Hitit: the search is repeated and the same flight and fare (flight numbers and times, fare basis codes) must still
    be offered at the same total. The fresh offer and shopping response replace the old ones (OrderCreate needs the
    current ones). A changed or missing fare is refused (search again) rather than guessed."""
    if len(wanted) != 1 or wanted[0].ht is None:
        raise RepriceError(422, "Choose one fare for this flight.", code="invalid_selection")
    ref = wanted[0]
    old = ref.ht
    flights, response_id = await hitit_results(request, factory)
    match = next(((flight, fare) for flight in flights if ht_flight_key(flight) == old.flight_key  # type: ignore[union-attr]
                  for fare in flight.fares if fare.fare_basis == old.fare_basis), None)  # type: ignore[union-attr]
    if match is None or not response_id:
        raise RepriceError(409, "This fare is no longer available. Search again and choose another fare.", code="fare_gone")
    flight, fare = match
    if fare.total_minor != old.total_minor or fare.currency != old.currency:  # type: ignore[union-attr]
        raise RepriceError(409, "The airline changed this fare's price. Search again to see the new price.", code="fare_gone")
    priced = []
    for kind, number in (("ADT", request.adults), ("CHD", request.children), ("INF", request.infants)):
        if number:
            if kind not in fare.each:
                raise RepriceError(422, "This fare can't be priced for these passengers. Search again.", code="adults_only")
            priced.append((kind, number, fare.each[kind]))
    fresh = replace(ref, ht=_ht_ref(flight, fare, response_id))
    return [fresh], fare.currency, priced, {"offer_id": fare.offer_id, "response_id": response_id, "pax_ids": [list(p) for p in fare.passengers]}


async def price_selection(request: FlightSearchRequest, wanted: list[FareRef], client: SouthairClient) -> tuple[str, list[FareRef], str, list[tuple[str, int, int]]]:
    """Repeat the search, find the same flights and fares, and price them.

    Returns (nld, fresh refs, currency, [(pax type, count, supplier cost each in minor units)]).
    Mixed passengers need per-type totals from fare_info: explicit TOTALs, or the per-type sums of
    the components when they add up exactly to FINAL_TOTAL. Adults alone use the search's adult
    total verified against FINAL_TOTAL. Anything else is refused rather than guessed.
    """
    data = await client.search(
        origin=request.origin, destination=request.destination, departure=request.departure_date,
        return_date=request.return_date, adults=request.adults, children=request.children, infants=request.infants,
    )
    nld, legs = normalize.legs(data)
    if not nld:
        raise RepriceError(502, "The flight supplier returned an unusable response. Search again.")
    fresh: list[FareRef] = []
    for ref in wanted:
        leg = next((leg for leg in legs if leg.route_key == ref.route_key), None)
        flight = next((f for f in (leg.flights if leg else []) if f.key == ref.flight_key), None)
        fare = next((f for f in (flight.fares if flight else []) if f.code == ref.fare_code), None)
        if fare is None:
            raise RepriceError(409, "This fare is no longer available. Search again and choose another fare.", code="fare_gone")
        fresh.append(FareRef(ref.direction, ref.route_key, ref.flight_key, fare.code, fare.fare_hash, fare.adult_total,
                             segment(ref.direction, leg, flight, fare), channel=ref.channel,
                             agency_id=ref.agency_id))

    fallback = await account_currency(client)
    counts = [("ADT", request.adults), ("CHD", request.children), ("INF", request.infants)]
    fare_info: dict | None = None
    try:
        fare_info = await client.fare_info(nld=nld, selections=[(r.route_key, r.fare_hash) for r in fresh])
    except SouthairError as error:
        logger.info("Fare info before booking unavailable", extra={"error_code": error.error_code})
    per_type = normalize.fare_info_totals(fare_info) if isinstance(fare_info, dict) else None
    final = normalize.fare_info_final_total(fare_info)
    if not (per_type and all(kind in per_type for kind, number in counts if number)) and (request.children or request.infants):
        # Live UAT: no per-type TOTAL. Per-type sums of the components, used only when they add up
        # exactly to the supplier's FINAL_TOTAL for this passenger mix; otherwise refused below.
        components = normalize.fare_info_component_totals(fare_info)
        if (components and final is not None and all(kind in components for kind, number in counts if number)
                and sum(to_minor(components[kind].value) * number for kind, number in counts if number) == to_minor(final.value)):
            per_type = {kind: normalize.Amount(components[kind].value, final.currency) for kind in components}
    if per_type and all(kind in per_type for kind, number in counts if number):
        currencies = {fare_currency(per_type[kind], fallback) for kind, number in counts if number}
        priced = [(kind, number, to_minor(per_type[kind].value)) for kind, number in counts if number]
    elif request.children == 0 and request.infants == 0 and all(r.adult_total for r in fresh):
        # Adults only: the search's per-adult totals, verified against fare_info's FINAL_TOTAL.
        # No verified total, no price: never confirm (or hold) on an unverified total.
        each = sum(to_minor(r.adult_total.value) for r in fresh)  # type: ignore[union-attr]
        if final is None:
            raise RepriceError(502, "The supplier didn't confirm the total for this fare, so it can't be confirmed. Try again.")
        if to_minor(final.value) != each * request.adults:
            raise RepriceError(409, "The supplier's total doesn't match this fare, so it can't be confirmed. Search again.")
        currencies = {fare_currency(r.adult_total, fallback) for r in fresh} | {fare_currency(final, fallback)}
        priced = [("ADT", request.adults, each)]
    else:
        raise RepriceError(422, "Child and infant fares can't be confirmed for this fare yet. Search for adults only.", code="adults_only")
    if len(currencies) != 1 or None in currencies:
        raise RepriceError(502, "The supplier's fare currency is unclear. This fare can't be confirmed.")
    return nld, fresh, currencies.pop(), priced  # type: ignore[return-value]


def verified_total_minor(fare_info: dict | None, counts: dict[str, int]) -> int | None:
    """The supplier total fare_info confirms for this passenger mix, in minor units, or None.

    Explicit per-type TOTALs (guide shape) when every booked type has one; otherwise
    FINAL_TOTAL (live UAT). Never computed from fare components.
    """
    per_type = normalize.fare_info_totals(fare_info) if isinstance(fare_info, dict) else None
    if per_type and all(kind in per_type for kind, number in counts.items() if number):
        return sum(to_minor(per_type[kind].value) * number for kind, number in counts.items() if number)
    final = normalize.fare_info_final_total(fare_info)
    return to_minor(final.value) if final else None


def search_selling_total(request: FlightSearchRequest, wanted: list[FareRef]) -> int | None:
    """Selling total at the search prices: adults only, from the search's per-adult totals.

    Children and infants had no search price, so the old total is unknown for them (None).
    """
    if request.children or request.infants or not all(ref.adult_total for ref in wanted):
        return None
    each = sell(sum(to_minor(ref.adult_total.value) for ref in wanted),  # type: ignore[union-attr]
                pricing_rules.for_fares(wanted, wanted[0].adult_total.currency),  # type: ignore[union-attr]
                summed_base([ref.adult_base_minor for ref in wanted]), wanted[0].provider == TEST_PROVIDER)
    if each is not None and wanted[0].provider == SOOPERFARE:
        each += sf_search_share(request.adults)
    return each * request.adults if each is not None else None


def price_change_allowed(old_total: int | None, new_total: int) -> bool:
    """The config point for a cap on price changes (FLIGHT_PRICE_CHANGE_LIMIT_MINOR). No cap: always allowed.

    With a cap, an increase above it is refused; an unknown old total can't be checked and is refused.
    """
    limit = settings.flight_price_change_limit_minor
    if limit is None:
        return True
    if old_total is None:
        return False
    return new_total - old_total <= limit


def booking_enabled(provider: str) -> bool:
    if provider == TEST_PROVIDER:
        return True  # its own switch is Integrations (checked at the hold)
    if provider == HITIT:
        return False  # PIA (Hitit) holds and tickets are not built yet: its fares stay requests
    if provider == KYTE:
        if kyte.sandbox():
            return settings.kyte_booking_enabled
        return settings.kyte_live_booking_enabled and bool(settings.kyte_payment_method)
    return settings.sooperfare_booking_enabled if provider == SOOPERFARE else settings.southair_booking_enabled


def can_book(viewer: BackOfficeUser, provider: str = "southair") -> bool:
    """Whether this signed-in user may hold this provider's fare: back office and agency users alike (travelian#375),
    never the website. A Kyte sandbox booking holds no real seat, so it stays back office only."""
    from app.core.field_visibility import BACK_OFFICE_ROLES, SEARCH_ROLES

    roles = BACK_OFFICE_ROLES if provider == KYTE and kyte.sandbox() else SEARCH_ROLES
    return booking_enabled(provider) and viewer.role in roles


_DOCUMENTS: dict[tuple[str, tuple[str, ...]], tuple[float, list[dict] | RepriceError]] = {}
DOCUMENTS_MAX = 2000  # cached selections; the oldest go first
DOCUMENTS_FAILURE_SECONDS = 60  # a failed read isn't retried at the supplier for this long


async def document_requirements(search_id: str, fare_ids: list[str], viewer: BackOfficeUser, sooperfare_factory=None) -> list[dict]:
    """Which travelers must give a CNIC or a passport for these fares, before the passenger form is sent (SooperFare's
    quote; other suppliers: none known up front). Kept for the quote's lifetime so a page reload doesn't ask again."""
    session = get_session(search_id, viewer.user_id)
    if session is None:
        raise RepriceError(404, "This search has expired. Search again.", code="search_expired")
    wanted = _selected_refs(session, fare_ids)
    provider = wanted[0].provider
    # The supplier is asked only for a fare that can really be held here (the same gate as checkout's payment options).
    if (provider != SOOPERFARE or not booking_enabled(provider)
            or any(restricted_airlines.segment_restricted(ref.segment) for ref in wanted)
            or (viewer.role == "website" and not settings.public_flight_booking_enabled)):
        return []
    key, now = (search_id, tuple(fare_ids)), _now()
    cached = _DOCUMENTS.get(key)
    if cached and cached[0] > now:
        if isinstance(cached[1], RepriceError):
            raise cached[1]
        return cached[1]
    from app.services.sooperfare_holds import required_documents

    try:
        _, _, _, context = await sf_price_selection(session.request, wanted, sooperfare_factory)
        result: list[dict] | RepriceError = required_documents(context.get("passengers") or [])
        until = now + QUOTE_TTL_SECONDS
    except (sooperfare.SooperfareError, RepriceError) as error:
        logger.warning("Document requirements not read", extra={"error_code": getattr(error, "error_code", None) or getattr(error, "code", None)})
        result = RepriceError(502, "The airline's document rules couldn't be read. Try again.")
        until = now + DOCUMENTS_FAILURE_SECONDS
    for old in [k for k, (expires, _) in _DOCUMENTS.items() if expires <= now]:
        _DOCUMENTS.pop(old, None)
    while len(_DOCUMENTS) >= DOCUMENTS_MAX:
        _DOCUMENTS.pop(min(_DOCUMENTS, key=lambda k: _DOCUMENTS[k][0]))
    _DOCUMENTS[key] = (until, result)
    if isinstance(result, RepriceError):
        raise result
    return result


async def reprice(search_id: str, fare_ids: list[str], viewer: BackOfficeUser, client_factory=None, sooperfare_factory=None,
                  kyte_factory=None, hitit_factory=None) -> "RepriceView":
    from app.schemas.live_flights import PassengerPrice, RepriceView

    session = get_session(search_id, viewer.user_id)
    if session is None:
        raise RepriceError(404, "This search has expired. Search again.", code="search_expired")
    wanted = _selected_refs(session, fare_ids)
    await suppliers.current()
    if not _sellable_to(viewer, wanted[0].provider, *(_ref_currency(ref) for ref in wanted)):
        raise RepriceError(404, FARE_GONE, code="fare_gone")  # Testing provider or non-PKR fare for an agency or the website
    provider, context, fee = wanted[0].provider, None, 0
    restricted = provider != TEST_PROVIDER and any(restricted_airlines.segment_restricted(ref.segment) for ref in wanted)
    if provider == TEST_PROVIDER and not await travelian_test.available(viewer):
        raise RepriceError(404, FARE_GONE, code="fare_gone")
    try:
        if provider == TEST_PROVIDER:
            nld = ""
            fresh, currency, priced, context = travelian_test.price_selection(session.request, wanted)
        elif provider == SOOPERFARE:
            nld = ""
            fresh, currency, priced, context = await sf_price_selection(session.request, wanted, sooperfare_factory)
            fee = int(context.get("platform_fee_minor") or 0)
        elif provider == KYTE:
            nld = ""
            fresh, currency, priced, context = await ky_price_selection(session.request, wanted, kyte_factory)
        elif provider == HITIT:
            nld = ""
            fresh, currency, priced, context = await ht_price_selection(session.request, wanted, hitit_factory)
        else:
            client = (client_factory or configured_client)()
            nld, fresh, currency, priced = await price_selection(session.request, wanted, client)
    except (SouthairError, sooperfare.SooperfareError, kyte.KyteError, hitit.HititError) as error:
        logger.warning("Reprice failed", extra={"error_code": error.error_code, "provider": provider})
        raise RepriceError(502, "The flight supplier couldn't reprice this fare. Try again.") from None
    if not _sellable_to(viewer, provider, currency):
        raise RepriceError(404, FARE_GONE, code="fare_gone")
    passengers = []
    adjust = pricing_rules.for_fares(wanted, currency)  # the rules as shown on the search, one per fare (direction)
    base_each = dict((context or {}).get("base_each") or {})  # the supplier's base fare per passenger, when it sends one
    discount = 0  # a negative rule may sell below cost
    for kind, number, cost_each in priced:
        selling_each = sell(cost_each, adjust, base_each.get(kind), provider == TEST_PROVIDER)
        if selling_each is None:
            raise RepriceError(409, "No selling price is configured for flights. Nothing was booked.", code="no_selling_price")
        discount += 0 if provider == TEST_PROVIDER else number * min(rule_minor(adjust, cost_each, base_each.get(kind)), 0)
        if kind == "ADT":  # SooperFare's platform fee, passed on across the adults (0 for Southair)
            selling_each += fee_share(fee, number)
        passengers.append((kind, number, cost_each, selling_each))
    supplier_total = sum(number * cost for _, number, cost, _ in passengers) + fee  # SooperFare: + its platform fee per booking
    selling_total = sum(number * selling for _, number, _, selling in passengers)
    if selling_total < supplier_total + discount:
        raise RepriceError(409, "The selling price doesn't cover the supplier's total for this fare. Nothing was booked.", code="no_selling_price")
    old_adult = sum(to_minor(r.adult_total.value) for r in wanted if r.adult_total)
    new_adult = sum(to_minor(r.adult_total.value) for r in fresh if r.adult_total)
    old_total = search_selling_total(session.request, wanted)
    price_changed = old_adult != new_adult or (old_total is not None and old_total != selling_total)
    if price_changed and not price_change_allowed(old_total, selling_total):
        raise RepriceError(409, f"The price changed from {money_text(old_total or 0, currency)} to {money_text(selling_total, currency)}, "
                                "more than the allowed change. Search again.", code="change_too_large")
    quote = Quote(
        id=secrets.token_urlsafe(16), user_id=viewer.user_id, request=session.request, nld=nld, refs=fresh, currency=currency,
        supplier_total_minor=supplier_total, selling_total_minor=selling_total, passengers=passengers,
        expires_at=_now() + QUOTE_TTL_SECONDS, price_changed=price_changed, old_total_minor=old_total,
        provider=provider, supplier_context=context,
    )
    if provider != TEST_PROVIDER and sum(number * rule_minor(adjust, cost, base_each.get(kind)) for kind, number, cost, _ in passengers) < 0:
        # As on the search results (_set_saving): the total without the global rule, less the total with it.
        without = pricing_rules.Adjust(agency=adjust.agency)
        saving = sum(number * (sell(cost, without, base_each.get(kind)) + (fee_share(fee, number) if kind == "ADT" else 0) - selling)
                     for kind, number, cost, selling in passengers)
        quote.discount_minor = saving if saving > 0 else None
    split = base_split([(kind, number, selling) for kind, number, _, selling in passengers], base_each, currency)
    quote.base_total_minor = split[0].amount_minor if split else None
    _store_quote(quote)
    from app.services.sooperfare_holds import required_documents

    view = RepriceView(
        documents=required_documents((context or {}).get("passengers") or []),
        quote_id=quote.id, expires_at=datetime.fromtimestamp(quote.expires_at, timezone.utc),
        selling_total=FlightMoney(amount_minor=selling_total, currency=currency),
        new_total=FlightMoney(amount_minor=selling_total, currency=currency),
        old_total=FlightMoney(amount_minor=old_total, currency=currency) if old_total is not None else None,
        passengers=[PassengerPrice(type=kind, count=number, selling_each=FlightMoney(amount_minor=selling, currency=currency)) for kind, number, _, selling in passengers],
        price_changed=price_changed, booking_enabled=can_book(viewer, provider) and not restricted,
        **dict(zip(("base_total", "taxes_total"), base_split([(kind, number, selling) for kind, number, _, selling in passengers],
                                                            base_each, currency) or ())),
        booking_mode="request" if restricted or provider == HITIT or (provider == KYTE and not can_book(viewer, KYTE)) else "hold",
    )
    old_each = (sell(sum(to_minor(r.adult_total.value) for r in wanted), adjust,  # type: ignore[union-attr]
                     summed_base([r.adult_base_minor for r in wanted]), provider == TEST_PROVIDER)
                if all(r.adult_total for r in wanted) else None)
    if old_each is not None and provider == SOOPERFARE:
        old_each += sf_search_share(session.request.adults)
    new_each = next((selling for kind, _, _, selling in passengers if kind == "ADT"), None)
    if old_each is not None:
        view.old_price_per_adult = FlightMoney(amount_minor=old_each, currency=currency)
    if new_each is not None:
        view.new_price_per_adult = FlightMoney(amount_minor=new_each, currency=currency)
    if old_each is not None and new_each is not None:
        view.price_difference_per_adult = FlightMoney(amount_minor=new_each - old_each, currency=currency)
    if viewer.visibility.cost_and_margin:
        view.supplier_total = FlightMoney(amount_minor=supplier_total, currency=currency)
        view.margin = FlightMoney(amount_minor=selling_total - supplier_total, currency=currency)
    return view
