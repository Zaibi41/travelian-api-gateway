"""The Fare Simulator's arithmetic: the same functions a flight search prices with (live_flights.sell, the flight pricing
rules, the agency's rules and SooperFare's platform fee), so the preview can't drift from what is sold."""

from __future__ import annotations

from app.db import flight_pricing_rules as rule_store
from app.schemas.fare_simulator import FareSimulation, FareSimulationResult
from app.services import agency_pricing, flight_pricing_rules as rules, live_flights


class SimulationRefused(Exception):
    def __init__(self, message: str):
        super().__init__(message)
        self.message = message


def simulate(body: FareSimulation) -> FareSimulationResult:
    if body.base_fare_minor is not None and body.base_fare_minor > body.fare_minor:
        raise SimulationRefused("The base fare can't be more than the total fare.")
    airline = (body.airline_code or "").upper() or None
    source = body.source if body.supplier == "sooperfare" else None
    channel = "b2b" if body.agency_id else body.channel
    if body.rule_id:
        rule = next((r for r in rule_store.list_rules() if r.id == body.rule_id), None)
        if rule is None or rule.product != "flights" or rule.supplier != body.supplier:
            raise SimulationRefused("Choose a flight rule of this supplier.")
    else:
        rule = rules.matching_rule(body.supplier, source, airline, channel=channel)
    own = agency_pricing.matching(body.agency_id, "flights", body.supplier, airline, "PKR")
    plain = rules.Adjust(((rule, 1),) if rule else ())  # type: ignore[arg-type]
    full = rules.Adjust(plain.parts, ((own, 1),) if own else ())  # type: ignore[arg-type]
    before = live_flights.sell(body.fare_minor, plain, body.base_fare_minor)
    price = live_flights.sell(body.fare_minor, full, body.base_fare_minor)
    fee = live_flights.sf_search_share(body.adults) if body.supplier == "sooperfare" else 0
    cost = (body.fare_minor + fee) * body.adults
    total = (price + fee) * body.adults
    return FareSimulationResult(
        adults=body.adults, supplier_fare_minor=body.fare_minor,
        taxes_minor=body.fare_minor - body.base_fare_minor if body.base_fare_minor is not None else None,
        markup_minor=before - body.fare_minor, agency_adjustment_minor=price - before, platform_fee_minor=fee,
        selling_minor=price + fee, total_cost_minor=cost, total_minor=total, margin_minor=total - cost,
        rule_id=rule.id if rule else None, agency_rule_id=own.id if own else None)
