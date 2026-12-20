"""The staff warning on a discount rule (issue 379): whether Travelian adds enough margin to these fares for it. A
discount is always limited to Travelian's cost (app.services.agency_pricing); this says so before a price shows it."""

from __future__ import annotations

from decimal import Decimal

from app.core.config import settings
from app.db.agency_pricing_rules import AgencyRule
from app.db.flight_pricing_rules import Rule


def _markup(product: str) -> tuple[Decimal, int]:
    """The product's markup from the settings: (percent, fixed paisa)."""
    if product == "flights":
        return max(settings.flight_markup_percent, Decimal(0)), max(settings.flight_markup_fixed_minor, 0)
    if product == "groups":
        return settings.group_ticketing_markup_percent or Decimal(0), settings.group_ticketing_markup_fixed_minor or 0
    return settings.hotel_markup_percent or Decimal(0), 0


def _global_adds(rule: AgencyRule, global_rules: list[Rule]) -> bool:
    """Whether some global rule adds to fares this agency rule covers (agencies are priced on the b2b channel)."""
    return any(
        g.active and g.product == rule.product and g.channel in ("b2b", "both")
        and (rule.supplier is None or g.supplier == rule.supplier)
        and (rule.airline_code is None or g.airline_code in (None, rule.airline_code))
        and (g.amount_minor > 0 or (g.percent_bp or 0) > 0)
        for g in global_rules)


def warning(rule: AgencyRule, global_rules: list[Rule]) -> str | None:
    if rule.direction != "discount":
        return None
    percent, fixed = _markup(rule.product)
    if not _global_adds(rule, global_rules):
        if not percent and not fixed:
            return ("Travelian adds no margin to these fares, so this discount is limited to Travelian's cost: "
                    "the agency pays the normal price.")
        larger = ((rule.kind == "percent" and not fixed and Decimal(rule.percent_bp or 0) / 100 > percent)
                  or (rule.kind == "fixed" and not percent and rule.amount_minor > fixed))
        if larger:
            return "This discount is larger than Travelian's margin on these fares, so it is limited to Travelian's cost."
    return None
