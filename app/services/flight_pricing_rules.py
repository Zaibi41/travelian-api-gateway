"""Which flight pricing rule applies to a fare, and its amount (app.db.flight_pricing_rules, migration 0041).

A fare matches a rule when the rule's supplier is the fare's supplier, and its source (SooperFare only) and airline are
the fare's or "any". The most specific matching rule applies, alone: airline and source > airline > source > the whole
supplier; between two equally specific ones, the one for a single channel (B2C or B2B). Flights and group fares have
their own rules. A group rule may also be for all suppliers: it applies only when none of the fare's own supplier's rules
does. Group rules have no source but may name a route, which ranks where the source does: airline and route >
airline > route > the whole supplier. A rule is per passenger per fare (a return trip priced as two fares, one each way, gets one on each):
a fixed Rs amount, or a percentage (plus or minus) of the passenger's supplier fare: its total, or its base fare when the
rule says so and the supplier sends one (otherwise the total). A percentage is rounded to a whole rupee. Rules are in
rupees: a fare in another currency gets none.

The active rules are kept in memory for CACHE_SECONDS (searches don't read the database each time); saving or deleting a
rule clears the copy at once. If the rules can't be read, no rule applies (the plain markup) until the next try.
"""

from __future__ import annotations

import logging
import time
from dataclasses import dataclass
from decimal import ROUND_HALF_UP, Decimal
from typing import Iterable

from app.db import flight_pricing_rules as store
from app.services import agency_pricing

logger = logging.getLogger(__name__)

CACHE_SECONDS = 30.0
_cache: tuple[float, list[store.Rule]] | None = None


def clear_cache() -> None:
    global _cache
    _cache = None


def _active_rules() -> list[store.Rule]:
    global _cache
    now = time.monotonic()
    if _cache is not None and _cache[0] > now:
        return _cache[1]
    try:
        rules = [rule for rule in store.list_rules(active_only=True) if rule.active]
    except Exception as error:  # the database is unavailable: the plain markup, and try again later
        logger.warning("Flight pricing rules not read", extra={"error_type": type(error).__name__})
        rules = []
    _cache = (now + CACHE_SECONDS, rules)
    return rules


def channel_for(role: str | None) -> str:
    """b2b: agency users. b2c: the website and Travelian staff."""
    return "b2b" if role in ("agency_owner", "agency_staff") else "b2c"


def matching_rule(supplier: str | None, source: str | None, airline_code: str | None,
                  rules: Iterable[store.Rule] | None = None, *, product: str = "flights", channel: str = "b2c",
                  route: str | None = None) -> store.Rule | None:
    supplier = (supplier or "").lower()
    source = (source or "").upper() or None
    airline_code = (airline_code or "").upper() or None
    best, best_rank = None, -1
    for rule in _active_rules() if rules is None else rules:
        every = rule.supplier == store.ALL_SUPPLIERS and product == "groups" and supplier in store.GROUP_SUPPLIERS
        if not rule.active or rule.product != product or not (every or rule.supplier == supplier) or rule.channel not in (channel, "both"):
            continue
        if rule.source is not None and rule.source != source:
            continue
        if rule.airline_code is not None and rule.airline_code != airline_code:
            continue
        if rule.route is not None and rule.route != route:
            continue
        rank = ((0 if every else 8) + (4 if rule.airline_code else 0) + (2 if rule.source or rule.route else 0)
                + (1 if rule.channel != "both" else 0))
        if rank > best_rank:
            best, best_rank = rule, rank
    return best


RUPEE_MINOR = 100


def _rule_raw(rule: store.Rule, cost_minor: Decimal, base_minor: Decimal | None) -> Decimal:
    """One rule's amount in minor units, not yet rounded: its fixed amount, or its percentage of the base fare or of
    the total fare. A rule on the base fare is 0 when the supplier sent no base fare: never a percentage of the total
    or of an estimated base (travelian#300)."""
    if rule.kind != "percent" or not rule.percent_bp:
        return Decimal(rule.amount_minor)
    if rule.basis == "base":
        return base_minor * rule.percent_bp / 10_000 if base_minor is not None else Decimal(0)
    return cost_minor * rule.percent_bp / 10_000


@dataclass(frozen=True)
class Adjust:
    """The pricing rules of the fares priced together, each with its share of the supplier price (1 for a single fare;
    for a trip of several fares, each fare's share of the adults' search price). minor() is the amount per passenger."""

    parts: tuple[tuple[store.Rule, Decimal], ...] = ()
    #: The agency's own rules for the same fares (app.services.agency_pricing), applied after these; minor() is only
    #: the global rules.
    agency: tuple[tuple[agency_pricing.AgencyRule, Decimal], ...] = ()

    def minor(self, cost_minor: int, base_minor: int | None = None) -> int:
        """Per passenger: the rules' amount for this supplier price (and base fare, when known), in whole rupees."""
        raw = sum((_rule_raw(rule, Decimal(cost_minor) * share, Decimal(base_minor) * share if base_minor is not None else None)
                   for rule, share in self.parts), Decimal(0))
        return int((raw / RUPEE_MINOR).quantize(Decimal("1"), ROUND_HALF_UP)) * RUPEE_MINOR


NO_RULE = Adjust()


def rule_adjust(supplier: str | None, source: str | None, airline_code: str | None, currency: str | None,
                *, product: str = "flights", channel: str = "b2c", route: str | None = None) -> Adjust:
    """The matching rule (none when none applies or the fare isn't in rupees)."""
    if (currency or "").upper() != "PKR":
        return NO_RULE
    rule = matching_rule(supplier, source, airline_code, product=product, channel=channel, route=route)
    return Adjust(((rule, Decimal(1)),)) if rule else NO_RULE


def adjustment(supplier: str | None, source: str | None, airline_code: str | None, currency: str | None,
               *, product: str = "flights", channel: str = "b2c", cost_minor: int = 0, base_minor: int | None = None,
               route: str | None = None) -> int:
    """The matching rule's amount in minor units per passenger, for this supplier price (0 when none applies or the fare
    isn't in rupees)."""
    return rule_adjust(supplier, source, airline_code, currency, product=product, channel=channel, route=route).minor(cost_minor, base_minor)


def _fare_rule(ref, currency: str | None) -> store.Rule | None:
    if (currency or "").upper() != "PKR":
        return None
    source = ref.sf.provider_id if getattr(ref, "sf", None) else None
    airline = (ref.segment or {}).get("airline_code") if getattr(ref, "segment", None) else None
    return matching_rule(ref.provider, source, airline, channel=getattr(ref, "channel", "b2c"))


def _agency_rule(ref, currency: str | None) -> agency_pricing.AgencyRule | None:
    airline = (ref.segment or {}).get("airline_code") if getattr(ref, "segment", None) else None
    return agency_pricing.matching(getattr(ref, "agency_id", None), "flights", ref.provider, airline, currency)


def for_fare(ref, currency: str | None) -> Adjust:
    """The rules for one fare of a search (app.services.live_flights.FareRef)."""
    rule, own = _fare_rule(ref, currency), _agency_rule(ref, currency)
    return Adjust(((rule, Decimal(1)),) if rule else (), ((own, Decimal(1)),) if own else ())


def for_fares(refs, currency: str | None) -> Adjust:
    """The rules of the fares booked together (one per direction). A percentage applies to its own fare's share of the
    price: each fare's adult search price over the trip's (equal shares when one is unknown)."""
    refs = list(refs)
    if len(refs) == 1:
        return for_fare(refs[0], currency)
    prices = [getattr(ref, "adult_total", None) for ref in refs]
    values = [Decimal(price.value) for price in prices if price is not None]
    whole = sum(values, Decimal(0))
    if len(values) == len(refs) and whole > 0:
        shares = [value / whole for value in values]
    else:
        shares = [Decimal(1) / len(refs)] * len(refs) if refs else []
    parts = tuple((rule, share) for rule, share in ((_fare_rule(ref, currency), share) for ref, share in zip(refs, shares)) if rule)
    own = tuple((rule, share) for rule, share in ((_agency_rule(ref, currency), share) for ref, share in zip(refs, shares)) if rule)
    return Adjust(parts, own)
