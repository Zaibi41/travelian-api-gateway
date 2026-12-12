"""Flight pricing rules: Rs per passenger on one supplier's fares (optionally one SooperFare source and/or one airline),
the most specific rule alone, never below the supplier's cost, and the same amount at search and at reprice (so the
price the customer saw is the price they confirm). No database: the active rules are patched in."""

from datetime import datetime, timezone
from decimal import Decimal
from unittest.mock import patch

import pytest

from app.core.config import settings
from app.db.flight_pricing_rules import Rule, RuleRefused, clean
from app.services import flight_pricing_rules as pricing_rules
from app.services import live_flights

from tests.sooperfare.test_agency_visibility import run_reprice, run_search
from tests.southair.fixtures import search_data
from tests.southair.test_reprice import STAFF, fake_client, guide_fare_id, searched

NOW = datetime(2026, 11, 27, tzinfo=timezone.utc)


def rule(supplier, amount_rupees, source=None, airline=None, active=True, rule_id=None):
    return Rule(rule_id or f"{supplier}-{source}-{airline}", supplier, source, airline, amount_rupees * 100, active, NOW)


@pytest.fixture
def rules(monkeypatch):
    """Set the active rules for a test (and clear the cache around it)."""
    current: list[Rule] = []
    pricing_rules.clear_cache()
    monkeypatch.setattr(pricing_rules, "_active_rules", lambda: current)
    yield current
    pricing_rules.clear_cache()


@pytest.fixture(autouse=True)
def markup():
    live_flights._sessions.clear()
    live_flights._quotes.clear()
    live_flights._account_currency = None
    # Rs 500 markup, so a Rs 100 rule has room above the cost (the floor has its own test).
    with patch.object(settings, "flight_markup_percent", Decimal("0")), patch.object(settings, "flight_markup_fixed_minor", 50_000):
        yield


def test_the_most_specific_rule_applies_alone():
    all_sf = [rule("sooperfare", -50), rule("sooperfare", -100, source="PK"), rule("sooperfare", -200, airline="PK"),
              rule("sooperfare", -300, source="PK", airline="PK"), rule("southair", 500)]
    match = lambda *args: pricing_rules.matching_rule(*args, rules=all_sf)  # noqa: E731
    assert match("sooperfare", "PK", "PK").amount_minor == -30_000      # source and airline
    assert match("sooperfare", "SABRE", "PK").amount_minor == -20_000   # airline beats source
    assert match("sooperfare", "PK", "EK").amount_minor == -10_000      # source
    assert match("sooperfare", "PA", "PA").amount_minor == -5_000       # the whole supplier
    assert match("southair", None, "Z8").amount_minor == 50_000
    assert match("kyte", None, "EK") is None
    assert pricing_rules.matching_rule("sooperfare", "PK", "PK", rules=[rule("sooperfare", -100, source="PK", active=False)]) is None


def test_rules_are_in_rupees_only(rules):
    rules.append(rule("kyte", -100))
    assert pricing_rules.adjustment("kyte", None, "EK", "PKR") == -10_000
    assert pricing_rules.adjustment("kyte", None, "EK", "EUR") == 0


def test_a_negative_rule_takes_its_full_amount_off_even_below_the_cost():
    assert live_flights.sell(45_770) == 95_800                 # 457.70 + Rs 500 -> 958
    assert live_flights.sell(45_770, -10_000) == 85_800        # Rs 100 off
    assert live_flights.sell(45_770, -60_000) == 35_800        # Rs 600 off: below the cost (457.70), as the owner chose
    assert live_flights.sell(45_770, 50_000) == 145_800        # Rs 500 on
    assert live_flights.sell(45_770, -10_000_000) == 100       # never below Rs 1
    assert live_flights.lowest_selling(2_800_000, -10_000) == 2_790_000 and live_flights.lowest_selling(2_800_000, 50_000) == 2_800_000


def test_unreadable_rules_mean_no_rule(monkeypatch):
    pricing_rules.clear_cache()

    def broken(active_only=False):
        raise RuntimeError("database down")

    monkeypatch.setattr(pricing_rules.store, "list_rules", broken)
    assert pricing_rules.adjustment("southair", None, "MM", "PKR") == 0
    pricing_rules.clear_cache()


def test_southair_rule_on_search_and_the_same_at_reprice(rules):
    rules.append(rule("southair", -100, airline="MM"))
    client = fake_client(search_data(), search_data(), fare_info={"FINAL_TOTAL": "915.40"})  # 2 adults x 457.70
    test, patcher, result = searched(STAFF, client)
    fare = next(f for f in result["journeys"][0]["flights"] if f["flight_number"] == "MM112")["fares"][0]
    assert fare["selling_price"]["amount_minor"] == 85_800  # 958 - 100
    assert fare["total_price"]["amount_minor"] == 2 * 85_800
    body = test.post("/v1/live-ticketing/flights/reprice", json={"search_id": result["search_id"], "fare_ids": [guide_fare_id(result)]}).json()
    patcher.stop()
    assert body["selling_total"]["amount_minor"] == 2 * 85_800 and body["price_changed"] is False


@pytest.mark.parametrize("other", [rule("southair", -100, airline="PK"), rule("sooperfare", -100), rule("southair", -100, active=False)])
def test_a_rule_for_another_airline_or_supplier_or_switched_off_changes_nothing(rules, other):
    rules.append(other)
    test, patcher, result = searched(STAFF, fake_client(search_data()))
    patcher.stop()
    fare = next(f for f in result["journeys"][0]["flights"] if f["flight_number"] == "MM112")["fares"][0]
    assert fare["selling_price"]["amount_minor"] == 95_800


def _round_trip(rules_now):
    body = {"origin": "KHI", "destination": "MUX", "departure_date": "2026-11-27", "return_date": "2026-11-30", "adults": 1}
    client = fake_client(search_data(round_trip=True), search_data(round_trip=True), fare_info={"FINAL_TOTAL": "857.70"})
    test, patcher, result = searched(STAFF, client, body)
    out_fare = next(f for f in result["journeys"][0]["flights"] if f["flight_number"] == "MM112")["fares"][0]
    ret_fare = result["journeys"][1]["flights"][0]["fares"][0]
    shown = out_fare["selling_price"]["amount_minor"] + ret_fare["selling_price"]["amount_minor"]
    priced = test.post("/v1/live-ticketing/flights/reprice", json={"search_id": result["search_id"], "fare_ids": [out_fare["id"], ret_fare["id"]]}).json()
    patcher.stop()
    return shown, priced["selling_total"]["amount_minor"]


def test_round_trip_gets_the_rule_on_each_fare_at_search_and_at_reprice(rules):
    plain_shown, plain_priced = _round_trip(rules)
    rules.append(rule("southair", -100))
    shown, priced = _round_trip(rules)
    assert plain_shown - shown == 20_000 and plain_priced - priced == 20_000  # Rs 100 off each way, the same at reprice


def test_sooperfare_source_rule_on_search_and_at_reprice(monkeypatch, rules):
    _, plain = run_search(monkeypatch, "super_admin", provider="PA")
    plain_fare = next(f for f in plain.json()["journeys"][0]["flights"] if f["flight_number"] == "PA400")["fares"][0]
    rules.append(rule("sooperfare", -100, source="PA"))
    _, ruled = run_search(monkeypatch, "super_admin", provider="PA")
    fare = next(f for f in ruled.json()["journeys"][0]["flights"] if f["flight_number"] == "PA400")["fares"][0]
    assert fare["selling_price"]["amount_minor"] == plain_fare["selling_price"]["amount_minor"] - 10_000
    repriced = run_reprice(monkeypatch, "super_admin")
    assert repriced.status_code == 200, repriced.text
    rules.clear()
    plain_reprice = run_reprice(monkeypatch, "super_admin").json()
    assert repriced.json()["selling_total"]["amount_minor"] == plain_reprice["selling_total"]["amount_minor"] - 10_000


@pytest.mark.parametrize("args,message", [
    (("airblue", None, None, -10_000), "Choose a supplier."),
    (("southair", "PK", None, -10_000), "SooperFare's sources"),
    (("sooperfare", "XX", None, -10_000), "SooperFare's sources"),
    (("sooperfare", None, "P", -10_000), "Choose an airline"),
    (("southair", None, None, 0), "whole rupees"),
    (("southair", None, None, -10_050), "whole rupees"),
    (("southair", None, None, 10_000_100), "at most Rs 100,000"),
])
def test_invalid_rules_are_refused(args, message):
    with pytest.raises(RuleRefused) as refused:
        clean(*args)
    assert refused.value.status == 422 and message in refused.value.message


def test_rule_fields_are_normalised():
    assert clean(" SooperFare ", "pk", "pk", -10_000) == ("sooperfare", "PK", "PK", -10_000)
    assert clean("kyte", "", "", 50_000) == ("kyte", None, None, 50_000)


def test_no_markup_and_a_minus_100_rule_sells_rs_100_under_the_supplier_price(rules):
    """The owner's case: supplier price Rs 28,000, no markup, -100 rule -> Rs 27,900 at search, and the booking price is
    accepted (not refused for being under the cost)."""
    rules.append(rule("southair", -100, airline="MM"))
    with patch.object(settings, "flight_markup_fixed_minor", 0):
        client = fake_client(search_data(total="28000.00"), search_data(total="28000.00"), fare_info={"FINAL_TOTAL": "56000.00"})
        test, patcher, result = searched(STAFF, client)
        fare = next(f for f in result["journeys"][0]["flights"] if f["flight_number"] == "MM112")["fares"][0]
        body = test.post("/v1/live-ticketing/flights/reprice", json={"search_id": result["search_id"], "fare_ids": [fare["id"]]})
        patcher.stop()
    assert fare["selling_price"]["amount_minor"] == 2_790_000
    assert body.status_code == 200, body.text
    assert body.json()["selling_total"]["amount_minor"] == 2 * 2_790_000 and body.json()["price_changed"] is False
    quote = live_flights.get_quote(body.json()["quote_id"], "u2")
    assert quote.supplier_total_minor == 5_600_000 and quote.selling_total_minor == 5_580_000  # Rs 100 x 2 under cost



# ---------- a percentage of the base fare or of the total fare (migration 0052) ----------

def pct(supplier, percent, basis="total", source=None, airline=None, product="flights", rule_id=None):
    """A percentage rule: percent as a number (2.5 = 2.5%, -5 = 5% off)."""
    return Rule(rule_id or f"{supplier}-{source}-{airline}-pct", supplier, source, airline, 0, True, NOW, product, "both",
                "percent", int(Decimal(str(percent)) * 100), basis)


def test_a_percentage_of_the_total_or_of_the_base_rounded_to_a_whole_rupee():
    on_total = pricing_rules.Adjust(((pct("sooperfare", -5), Decimal(1)),))
    on_base = pricing_rules.Adjust(((pct("sooperfare", 5, "base"), Decimal(1)),))
    assert on_total.minor(2_487_600) == -124_400              # 5% of Rs 24,876 = 1,243.80 -> Rs 1,244 off
    assert on_base.minor(2_487_600, 1_433_000) == 71_700      # 5% of the base Rs 14,330 = 716.50 -> Rs 717 (half up)
    assert on_base.minor(2_487_600) == 0                      # no base fare sent: the rule adds nothing (travelian#300)


def test_a_fixed_amount_is_the_same_whatever_the_price():
    fixed = pricing_rules.Adjust(((rule("kyte", -500), Decimal(1)),))
    assert fixed.minor(1_000_000) == fixed.minor(9_000_000, 100_000) == -50_000


def test_sell_with_a_percentage_rule():
    adjust = pricing_rules.Adjust(((pct("southair", 5), Decimal(1)),))
    assert live_flights.sell(2_800_000, adjust) == 2_800_000 + 50_000 + 140_000            # Rs 28,000 + Rs 500 markup + 5%
    minus = pricing_rules.Adjust(((pct("southair", -5), Decimal(1)),))
    assert live_flights.sell(2_800_000, minus) == 2_800_000 + 50_000 - 140_000
    assert live_flights.lowest_selling(2_800_000, minus) == 2_660_000                      # 5% under the cost is allowed


def test_a_trip_of_two_fares_takes_each_fares_own_percentage(rules):
    """Outbound Rs 30,000 with 10% off, return Rs 10,000 with no rule: 10% of the outbound's share only."""
    Amount = live_flights.normalize.Amount
    out = live_flights.FareRef("outbound", "KHIMUX", "a", "Y", "", Amount(Decimal("30000"), "PKR"), {"airline_code": "PK"})
    back = live_flights.FareRef("return", "MUXKHI", "b", "Y", "", Amount(Decimal("10000"), "PKR"), {"airline_code": "PA"})
    rules.append(pct("southair", -10, airline="PK"))
    adjust = pricing_rules.for_fares([out, back], "PKR")
    assert adjust.minor(4_000_000) == -300_000                                             # Rs 3,000 off: 10% of 30,000
    rules.append(rule("southair", 200, airline="PA"))
    assert pricing_rules.for_fares([out, back], "PKR").minor(4_000_000) == -280_000        # and Rs 200 on the return


def test_percentage_rules_are_in_rupees_only(rules):
    rules.append(pct("kyte", 5))
    assert pricing_rules.adjustment("kyte", None, "EK", "EUR", cost_minor=1_000_000) == 0
    assert pricing_rules.adjustment("kyte", None, "EK", "PKR", cost_minor=1_000_000) == 50_000


def test_southair_percentage_on_the_base_fare_is_not_applied_without_a_base_fare(rules):
    """Southair's search sends no base fare: a rule on the base fare adds nothing (never a percentage of the total or of
    an estimated base, travelian#300), the same at reprice."""
    rules.append(pct("southair", -10, "base", airline="MM"))
    with patch.object(settings, "flight_markup_fixed_minor", 0):
        client = fake_client(search_data(total="28000.00"), search_data(total="28000.00"), fare_info={"FINAL_TOTAL": "56000.00"})
        test, patcher, result = searched(STAFF, client)
        fare = next(f for f in result["journeys"][0]["flights"] if f["flight_number"] == "MM112")["fares"][0]
        body = test.post("/v1/live-ticketing/flights/reprice", json={"search_id": result["search_id"], "fare_ids": [fare["id"]]})
        patcher.stop()
    assert fare["selling_price"]["amount_minor"] == 2_800_000                              # Rs 28,000, no discount
    assert "base_total" not in fare or fare["base_total"] is None                          # no split shown either
    assert body.status_code == 200, body.text
    assert body.json()["selling_total"]["amount_minor"] == 2 * 2_800_000 and body.json()["price_changed"] is False
    assert body.json().get("base_total") is None


def _pa400(monkeypatch):
    _, search = run_search(monkeypatch, "super_admin", provider="PA")
    return next(f for f in search.json()["journeys"][0]["flights"] if f["flight_number"] == "PA400")["fares"][0]


def _percent_off(monkeypatch, rules, basis):
    """Rs taken off PA400's first fare by a -10% rule, at search and at reprice (they must agree)."""
    rules.clear()
    plain = _pa400(monkeypatch)
    plain_reprice = run_reprice(monkeypatch, "super_admin").json()
    rules.append(pct("sooperfare", -10, basis, source="PA"))
    fare = _pa400(monkeypatch)
    repriced = run_reprice(monkeypatch, "super_admin")
    assert repriced.status_code == 200, repriced.text
    off = plain["selling_price"]["amount_minor"] - fare["selling_price"]["amount_minor"]
    off_at_reprice = plain_reprice["selling_total"]["amount_minor"] - repriced.json()["selling_total"]["amount_minor"]
    assert off == off_at_reprice and repriced.json()["price_changed"] is False
    return off


def test_sooperfare_base_fare_and_taxes_are_the_suppliers_at_search_and_at_reprice(monkeypatch, rules):
    """travelian#300: the base fare shown is SooperFare's own (PA400: Rs 11,030), never an estimated share of the total;
    taxes and fees are the rest of the selling total, so the lines add up. A rule on the base fare uses that base."""
    rules.clear()
    fare = _pa400(monkeypatch)
    repriced = run_reprice(monkeypatch, "super_admin").json()
    assert fare["base_total"]["amount_minor"] == 1_103_000
    assert fare["base_total"]["amount_minor"] + fare["taxes_total"]["amount_minor"] == fare["total_price"]["amount_minor"]
    assert repriced["base_total"]["amount_minor"] == 1_103_000
    assert repriced["base_total"]["amount_minor"] + repriced["taxes_total"]["amount_minor"] == repriced["selling_total"]["amount_minor"]
    rules.append(pct("sooperfare", -3, "base", source="PA"))
    discounted = _pa400(monkeypatch)
    assert discounted["base_total"]["amount_minor"] == 1_103_000                            # still the airline's base
    assert fare["total_price"]["amount_minor"] - discounted["total_price"]["amount_minor"] == 33_100  # 3% of Rs 11,030 = 330.90 -> Rs 331


def test_sooperfare_percentage_on_the_base_or_the_total_at_search_and_at_reprice(monkeypatch, rules):
    """PA400's fare (quote_PA.json): base Rs 11,030, total Rs 22,050. 10% off the base is Rs 1,103; off the total, Rs 2,205."""
    on_base = _percent_off(monkeypatch, rules, "base")
    on_total = _percent_off(monkeypatch, rules, "total")
    assert on_base == 110_300
    assert on_total == 220_500  # 10% of the total Rs 22,050


@pytest.mark.parametrize("kind,amount,percent,basis,product,message", [
    ("percent", 0, None, "total", "flights", "Enter the percentage"),
    ("percent", 0, 0, "total", "flights", "Enter the percentage"),
    ("percent", 0, 5001, "total", "flights", "at most 50%"),
    ("percent", 0, -5001, "base", "flights", "at most 50%"),
    ("percent", 0, 500, "net", "flights", "base fare or the total fare"),
    ("percent", 0, 500, "base", "groups", "only be a percentage of the total"),
    ("other", 0, 500, "total", "flights", "fixed amount or a percentage"),
])
def test_invalid_percentage_rules_are_refused(kind, amount, percent, basis, product, message):
    from app.db.flight_pricing_rules import clean_value

    with pytest.raises(RuleRefused) as refused:
        clean_value(kind, amount, percent, basis, product)
    assert refused.value.status == 422 and message in refused.value.message


def test_percentage_values_are_normalised():
    from app.db.flight_pricing_rules import clean_value

    assert clean_value("percent", 9_900, -500, "base", "flights") == ("percent", 0, -500, "base")    # the amount is dropped
    assert clean_value("percent", 0, 250, "total", "groups") == ("percent", 0, 250, "total")         # groups: % of the total
    assert clean_value("fixed", 50_000, 500, "base", "flights") == ("fixed", 50_000, None, "total")  # a fixed amount: total
