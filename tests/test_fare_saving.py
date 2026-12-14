"""Issue 328: when a pricing rule discounts a fare, search results carry the total without the discount (original_total)
and the difference (saving), for every supplier; nothing when the rule adds to the price or there is no rule."""

from decimal import Decimal
from unittest.mock import patch

from app.core.config import settings
from app.schemas.live_flights import FareView, FlightMoney
from app.services import flight_pricing_rules as pricing_rules
from app.services import live_flights

from tests.sooperfare.test_agency_visibility import run_search
from tests.southair.fixtures import search_data
from tests.southair.test_reprice import STAFF, fake_client, searched
from tests.test_flight_pricing_rules import markup, pct, rule, rules  # noqa: F401 - fixtures


def _mm112(rule_now, rules_now):
    if rule_now:
        rules_now.append(rule_now)
    test, patcher, result = searched(STAFF, fake_client(search_data()))
    patcher.stop()
    return next(f for f in result["journeys"][0]["flights"] if f["flight_number"] == "MM112")["fares"][0]


def test_a_discount_rule_shows_the_original_total_and_the_saving(rules):
    fare = _mm112(rule("southair", -100, airline="MM"), rules)  # 2 adults, Rs 958 each before the rule
    assert fare["total_price"]["amount_minor"] == 2 * 85_800
    assert fare["original_total"]["amount_minor"] == 2 * 95_800
    assert fare["saving"]["amount_minor"] == 20_000
    assert fare["original_total"]["amount_minor"] - fare["saving"]["amount_minor"] == fare["total_price"]["amount_minor"]


def test_no_rule_or_a_markup_rule_shows_no_saving(rules):
    for fare in (_mm112(None, rules), _mm112(rule("southair", 500, airline="MM", rule_id="up"), rules)):
        assert fare.get("original_total") is None and fare.get("saving") is None


def test_a_percentage_discount_from_sooperfare_shows_a_saving_and_no_supplier_name(monkeypatch, rules):
    rules.append(pct("sooperfare", -3))
    _, response = run_search(monkeypatch, "agency_owner", provider="PA")
    assert response.status_code == 200, response.text
    fares = [fare for journey in response.json()["journeys"] for flight in journey["flights"] for fare in flight["fares"]
             if flight["flight_number"].startswith("PA")]  # SooperFare's Airblue fares; the Southair ones have no rule
    assert len(fares) >= 3 and len({fare["saving"]["amount_minor"] for fare in fares}) > 1  # each fare option its own saving
    for fare in fares:
        assert fare["saving"]["amount_minor"] > 0
        assert fare["original_total"]["amount_minor"] - fare["saving"]["amount_minor"] == fare["total_price"]["amount_minor"]
        assert fare.get("supplier") is None


def test_each_passenger_type_counts_toward_the_saving():
    """Kyte / Hitit style: a price per passenger type; a Rs 100 rule off 2 adults and 1 child is Rs 300."""
    adjust = pricing_rules.Adjust(((rule("kyte", -100), Decimal(1)),))
    counts, each = [("ADT", 2), ("CHD", 1)], {"ADT": 1_000_000, "CHD": 800_000}
    with patch.object(settings, "flight_markup_fixed_minor", 0):
        view = FareView(id="f", name="Y")
        live_flights._set_total(view, live_flights.selling_by_type(counts, each, adjust_minor=adjust), "PKR")
        live_flights._set_saving(view, counts, each, adjust_minor=adjust)
    assert view.saving == FlightMoney(amount_minor=30_000, currency="PKR")
    assert view.original_total == FlightMoney(amount_minor=2_800_000, currency="PKR")
