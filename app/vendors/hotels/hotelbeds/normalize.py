"""Hotelbeds availability, check-rate and content answers -> the same plain hotel records RateHawk's normaliser makes.

- A rate's `rateKey` rides in Rate.book_hash (it never leaves the gateway); Hotelbeds-only facts are in RateExtra.
- Only rates Travelian can sell are kept: paid to Hotelbeds (paymentType AT_WEB, not AT_HOTEL), not opaque package rates
  (packaging, which may only be sold with other products), and covering every room searched.
- `net` is what Travelian pays for the whole stay and all the rate's rooms. With hotelMandatory, `sellingRate` is the
  lowest price the hotel allows it to be sold at.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import date, datetime, timezone
from decimal import Decimal, InvalidOperation

from app.vendors.hotels.ratehawk.normalize import HotelContent, Rate

IMAGE_PREFIX = "https://photos.hotelbeds.com/giata/bigger/"  # 800 px wide (Hotelbeds' image sizes)
MAX_IMAGES = 10


@dataclass(frozen=True)
class RateExtra:
    rate_key: str
    rate_type: str  # BOOKABLE | RECHECK (RECHECK needs a check-rate call before booking)
    rate_comments_id: str | None
    min_selling: Decimal | None  # sellingRate when hotelMandatory


@dataclass(frozen=True)
class HotelRates:
    code: int
    name: str
    star_rating: int | None
    city: str | None
    rates: list[tuple[Rate, RateExtra]]


def _decimal(value) -> Decimal | None:
    try:
        return Decimal(str(value)) if value not in (None, "") else None
    except InvalidOperation:
        return None


def stars(category_code: str | None) -> int | None:
    """'4EST' / '5LUX' / '3*' -> 4 / 5 / 3. Keys, apartments and others without a leading 1-5 -> None."""
    match = re.match(r"^([1-5])", category_code or "")
    return int(match.group(1)) if match else None


def words(text: str | None, fallback: str) -> str:
    """'DOUBLE STANDARD' -> 'Double Standard'."""
    text = " ".join((text or "").split())
    return text.title() if text.isupper() else (text or fallback)


def _when(value) -> datetime | None:
    try:
        moment = datetime.fromisoformat(str(value))
    except (TypeError, ValueError):
        return None
    return moment.astimezone(timezone.utc).replace(tzinfo=None) if moment.tzinfo else moment


def cancellation(raw: dict, amount: Decimal, now: datetime | None = None) -> tuple[str, datetime | None]:
    if (raw.get("rateClass") or "").upper() == "NRF":
        return "non_refundable", None
    now = now or datetime.now(timezone.utc).replace(tzinfo=None)
    policies = [(when, _decimal(p.get("amount")) or Decimal("0")) for p in raw.get("cancellationPolicies") or [] if (when := _when(p.get("from")))]
    if not policies:
        return "charges_apply", None
    first = min(when for when, _ in policies)
    if first > now:
        return "free_until", first
    if any(charge >= amount for when, charge in policies if when <= now):
        return "non_refundable", None
    return "charges_apply", None


def rate(raw: dict, room_name: str, currency: str, nights: int, rooms: int, adults: int, children: int) -> tuple[Rate, RateExtra] | None:
    key, amount = raw.get("rateKey"), _decimal(raw.get("net"))
    if not key or amount is None or amount <= 0 or not currency:
        return None
    if (raw.get("paymentType") or "AT_WEB") != "AT_WEB" or raw.get("packaging") is True:
        return None
    if raw.get("rooms", rooms) != rooms or raw.get("adults", adults) != adults or raw.get("children", children) != children:
        return None
    kind, free_until = cancellation(raw, amount)
    min_selling = _decimal(raw.get("sellingRate")) if raw.get("hotelMandatory") else None
    board = words(raw.get("boardName"), "Meal info not available")
    return (Rate(match_hash=None, book_hash=key, room_name=room_name, board=board, amount=amount, currency=currency.upper(), nights=nights,
                 cancellation=kind, free_cancellation_until=free_until),
            RateExtra(rate_key=key, rate_type=(raw.get("rateType") or "BOOKABLE").upper(), rate_comments_id=raw.get("rateCommentsId"),
                      min_selling=min_selling))


def availability(data: dict | None, check_in: date, check_out: date, rooms: int, adults: int, children: int) -> list[HotelRates]:
    """`adults` / `children`: totals over all `rooms` (one occupancy)."""
    nights = max((check_out - check_in).days, 1)
    out = []
    for raw in ((data or {}).get("hotels") or {}).get("hotels") or []:
        code, name = raw.get("code"), (raw.get("name") or "").strip()
        if not isinstance(code, int) or not name:
            continue
        currency = raw.get("currency") or ""
        found = []
        for room in raw.get("rooms") or []:
            room_name = words(room.get("name"), "Room")
            for item in room.get("rates") or []:
                if (made := rate(item, room_name, currency, nights, rooms, adults, children)):
                    found.append(made)
        if found:
            out.append(HotelRates(code=code, name=name, star_rating=stars(raw.get("categoryCode")), city=raw.get("destinationName"), rates=found))
    return out


def checked_rate(data: dict | None, rate_key: str) -> dict | None:
    """The rate a check-rate answer returns (Hotelbeds may give it a new rateKey; the first rate is the one asked about)."""
    hotel = (data or {}).get("hotel") or (data or {}).get("hotels") or {}  # the OpenAPI names it "hotels", examples "hotel"
    rates = [item for room in hotel.get("rooms") or [] for item in room.get("rates") or []]
    return next((item for item in rates if item.get("rateKey") == rate_key), rates[0] if rates else None)


def _content(value) -> str | None:
    if isinstance(value, dict):
        value = value.get("content")
    value = " ".join(str(value).split()) if value else ""
    return value or None


def images(raw: dict) -> tuple[str, ...]:
    """Photo URLs on Hotelbeds' image server, general photos first, in Hotelbeds' order. Unsafe paths are dropped."""
    items = [item for item in raw.get("images") or [] if isinstance(item, dict) and isinstance(item.get("path"), str)]
    items.sort(key=lambda item: (item.get("imageTypeCode") != "GEN", item.get("visualOrder") or item.get("order") or 999))
    out = []
    for item in items:
        path = item["path"].lstrip("/")
        if re.fullmatch(r"[A-Za-z0-9/._-]+", path) and ".." not in path:
            out.append(IMAGE_PREFIX + path)
        if len(out) == MAX_IMAGES:
            break
    return tuple(out)


@dataclass(frozen=True)
class HotelDetails:
    content: HotelContent
    phone: str | None


def content(raw: dict) -> HotelDetails | None:
    code, name = raw.get("code"), _content(raw.get("name"))
    if not isinstance(code, int) or not name:
        return None
    address = ", ".join(part for part in (_content(raw.get("address")), raw.get("postalCode") or None) if part) or None
    phones = [p.get("phoneNumber") for p in raw.get("phones") or [] if isinstance(p, dict) and p.get("phoneNumber")]
    return HotelDetails(HotelContent(hid=code, name=name, star_rating=stars(raw.get("categoryCode")), city=_content(raw.get("city")),
                                     country_code=raw.get("countryCode"), address=address, images=images(raw)),
                        phones[0] if phones else None)


def rate_comments(data) -> str | None:
    """Every `description` under rate comments, in order, without repeats."""
    found: list[str] = []

    def walk(node) -> None:
        if isinstance(node, dict):
            for key, value in node.items():
                if key == "description" and isinstance(value, str) and value.strip():
                    text = " ".join(value.split())
                    if text not in found:
                        found.append(text)
                elif key != "auditData":
                    walk(value)
        elif isinstance(node, list):
            for item in node:
                walk(item)

    walk(data)
    return "\n".join(found) or None


def destinations(data: dict | None) -> list[dict]:
    """Content API destinations -> [{code, name, country_code}]."""
    out = []
    for raw in (data or {}).get("destinations") or []:
        name = _content(raw.get("name"))
        if raw.get("code") and name:
            out.append({"code": str(raw["code"]), "name": name, "country_code": raw.get("countryCode") or raw.get("isoCode")})
    return out
