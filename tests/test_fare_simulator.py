"""Fare Simulator (travelian#474): it prices with the search's own functions."""

from datetime import datetime, timezone
from decimal import Decimal

import pytest

from app.db import flight_pricing_rules as rule_store
from app.schemas.fare_simulator import FareSimulation
from app.services import agency_pricing, fare_simulator, flight_pricing_rules as rules, live_flights


def rule(**extra):
    values = {"id": "r-1", "supplier": "southair", "source": None, "airline_code": None, "amount_minor": 50_000, "active": True,
              "updated_at": datetime.now(timezone.utc)}
    return rule_store.Rule(**{**values, **extra})


@pytest.fixture(autouse=True)
def plain(monkeypatch):
    monkeypatch.setattr(live_flights.settings, "flight_markup_percent", Decimal(0))
    monkeypatch.setattr(live_flights.settings, "flight_markup_fixed_minor", 0)
    monkeypatch.setattr(agency_pricing, "_active_rules", lambda: [])
    monkeypatch.setattr(rules, "_active_rules", lambda: [rule()])


def run(**extra):
    return fare_simulator.simulate(FareSimulation(**{"supplier": "southair", "fare_minor": 2_000_000, **extra}))


def test_active_rule_and_margin():
    result = run(base_fare_minor=1_500_000, adults=2)
    assert (result.selling_minor, result.markup_minor, result.taxes_minor, result.margin_minor, result.total_minor) == (
        2_050_000, 50_000, 500_000, 100_000, 4_100_000)
    assert result.rule_id == "r-1" and result.platform_fee_minor == 0


def test_a_switched_off_rule_can_be_tried(monkeypatch):
    monkeypatch.setattr(rule_store, "list_rules", lambda: [rule(id="r-off", amount_minor=-10_000, active=False)])
    assert run(rule_id="r-off").selling_minor == 1_990_000
    with pytest.raises(fare_simulator.SimulationRefused):
        run(rule_id="r-off", supplier="kyte")


def test_a_base_fare_above_the_total_is_refused():
    with pytest.raises(fare_simulator.SimulationRefused):
        run(base_fare_minor=3_000_000)
