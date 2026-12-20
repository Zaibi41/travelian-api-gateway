"""Per-agency pricing rules (frontend issue 379): what one agency pays more or less than everyone on its channel.

Order: the supplier cost, the product's markup, the global pricing rule (app.services.flight_pricing_rules), then this
agency's rule. It adds to the price; it never replaces the global rule.

Which rule: an active rule of the agency and product, in its dates (Pakistan date of the price, not the travel date), whose
provider and airline are the fare's or "any". The most specific one applies, alone: provider and airline > airline >
provider.

Amount: per passenger (flights, group fares) or per stay (hotels): a fixed Rs amount, or a percentage of the supplier's
base fare or total fare, rounded to a whole rupee. A base fare rule uses the total fare when the supplier sends no base fare.

Floor: a discount never takes the price below Travelian's cost (the supplier price; for hotels also the hotel's own minimum
selling price). A price a global rule already put below cost is not lowered further.

With no rule every price is exactly what it was. The rules are cached like the global ones; if they can't be read (also:
migration 0066 has not run yet) the last copy read is used, or none.
"""

from __future__ import annotations

import logging
import time
from datetime import date, datetime
from decimal import ROUND_CEILING, ROUND_HALF_UP, Decimal
from zoneinfo import ZoneInfo

from app.db import agency_pricing_rules as store
from app.db.agency_pricing_rules import AgencyRule

logger = logging.getLogger(__name__)

CACHE_SECONDS = 30.0
#: A rule's "limited to cost" time is written at most this often.
FLOOR_NOTE_SECONDS = 3600
_cache: tuple[float, list[AgencyRule]] | None = None
_noted: dict[str, float] = {}


def clear_cache() -> None:
    global _cache
    _cache = None
    _noted.clear()


def today() -> date:
    return datetime.now(ZoneInfo("Asia/Karachi")).date()


def _active_rules() -> list[AgencyRule]:
    global _cache
    now = time.monotonic()
    if _cache is not None and _cache[0] > now:
        return _cache[1]
    try:
        rules = store.list_active()
    except Exception as error:  # noqa: BLE001 - no database or no table yet: keep what was read before
        logger.warning("Agency pricing rules not read", extra={"error_type": type(error).__name__})
        rules = _cache[1] if _cache else []
    _cache = (now + CACHE_SECONDS, rules)
    return rules


def has_rules(agency_id: str | None, product: str) -> bool:
    return bool(agency_id) and any(r.agency_id == agency_id and r.product == product for r in _active_rules())


def matching(agency_id: str | None, product: str, supplier: str | None, airline_code: str | None,
             currency: str | None) -> AgencyRule | None:
    """The agency's rule for one fare; None for Travelian's own prices (no agency) and fares not in rupees."""
    if not agency_id or (currency or "").upper() != "PKR":
        return None
    supplier = (supplier or "").lower()
    airline_code = (airline_code or "").upper() or None
    day = today()
    best, best_rank = None, 0
    for rule in _active_rules():
        if rule.agency_id != agency_id or rule.product != product or not rule.active:
            continue
        if (rule.starts_on and day < rule.starts_on) or (rule.ends_on and day > rule.ends_on):
            continue
        if (rule.supplier and rule.supplier != supplier) or (rule.airline_code and rule.airline_code != airline_code):
            continue
        rank = (2 if rule.airline_code else 0) + (1 if rule.supplier else 0)
        if rank > best_rank:
            best, best_rank = rule, rank
    return best


def parts(agency_id: str | None, product: str, supplier: str | None, airline_code: str | None,
          currency: str | None) -> tuple[tuple[AgencyRule, Decimal], ...]:
    rule = matching(agency_id, product, supplier, airline_code, currency)
    return ((rule, Decimal(1)),) if rule else ()


def apply(price_minor: int, cost_minor: int, rule_parts, base_minor: int | None = None, floor_minor: int | None = None) -> int:
    """The price after the agency's rules. price_minor: the price after the global rules; cost_minor: Travelian's cost
    (and the floor of a discount, unless floor_minor is higher); rule_parts: ((rule, its share of the fares priced
    together), ...)."""
    if not rule_parts:
        return price_minor
    raw = Decimal(0)
    for rule, share in rule_parts:
        if rule.kind == "percent":
            fare = base_minor if rule.basis == "base" and base_minor is not None else cost_minor
            amount = Decimal(fare) * share * (rule.percent_bp or 0) / 10_000
        else:
            amount = Decimal(rule.amount_minor)
        raw += -amount if rule.direction == "discount" else amount
    change = int((raw / 100).quantize(Decimal("1"), ROUND_HALF_UP)) * 100
    result = price_minor + change
    if change < 0:
        floor = min(price_minor, int((Decimal(max(cost_minor, floor_minor or 0)) / 100).quantize(Decimal("1"), ROUND_CEILING)) * 100)
        if result < floor:
            result = floor
            for rule, _ in rule_parts:
                if rule.direction == "discount":
                    _note_floor(rule.id)
    return max(result, 100)


def _note_floor(rule_id: str) -> None:
    now = time.monotonic()
    if _noted.get(rule_id, 0) > now:
        return
    _noted[rule_id] = now + FLOOR_NOTE_SECONDS
    try:
        store.mark_floor_hit(rule_id)
    except Exception as error:  # noqa: BLE001 - only the staff warning; the price is already right
        logger.warning("Agency pricing floor not noted", extra={"error_type": type(error).__name__})
