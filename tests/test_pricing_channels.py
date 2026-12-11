"""Pricing rules by product (flights, groups) and channel (b2c, b2b, both)."""

import asyncio
from datetime import datetime, timezone
from unittest.mock import patch

import pytest

from app.core.field_visibility import NONE, BackOfficeUser
from app.db.flight_pricing_rules import Rule, RuleRefused, clean
from app.schemas.group_ticketing import GroupTicket
from app.services import flight_pricing_rules as rules_service, group_ticketing_view as view, live_flights
from app.services.group_ticketing_view import GroupMoney
from tests.test_fare_totals import southair

NOW = datetime.now(timezone.utc)


def rule(amount, supplier="southair", product="flights", channel="both", airline=None, source=None, active=True):
    return Rule("r", supplier, source, airline, amount, active, NOW, product, channel)


def match(rules, channel="b2c", product="flights", supplier="southair", airline="PK"):
    found = rules_service.matching_rule(supplier, None, airline, rules, product=product, channel=channel)
    return found.amount_minor if found else None


def test_channel_for_role():
    assert [rules_service.channel_for(r) for r in ("agency_owner", "agency_staff", "super_admin", "staff", "website", "customer", None)] == \
        ["b2b", "b2b", "b2c", "b2c", "b2c", "b2c", "b2c"]


def test_a_rule_for_one_channel_is_never_used_on_the_other():
    assert match([rule(100, channel="b2b")], "b2c") is None
    assert match([rule(100, channel="b2b")], "b2b") == 100
    assert match([rule(100)], "b2c") == match([rule(100)], "b2b") == 100


def test_the_channel_rule_beats_both_but_not_a_more_specific_airline_rule():
    rules = [rule(100), rule(200, channel="b2b"), rule(300, airline="PK")]
    assert match(rules, "b2b") == 300 and match(rules, "b2c") == 300
    assert match(rules, "b2b", airline="PA") == 200 and match(rules, "b2c", airline="PA") == 100


def test_flight_rules_never_apply_to_groups_and_the_other_way():
    assert match([rule(100)], product="groups") is None
    assert match([rule(100, supplier="skypass", product="groups")], supplier="skypass") is None
    assert match([rule(100, supplier="skypass", product="groups")], supplier="skypass", product="groups") == 100


@pytest.mark.parametrize("args", [("skypass", None, None, 10_000, "flights", "both"), ("southair", None, None, 10_000, "groups", "both"),
                                  ("southair", None, None, 10_000, "hotels", "both"), ("southair", None, None, 10_000, "flights", "web"),
                                  ("skypass", "PK", None, 10_000, "groups", "both")])
def test_wrong_product_supplier_or_channel_is_refused(args):
    with pytest.raises(RuleRefused):
        clean(*args)


def ticket(vendor="skypass", flight="PK301"):
    return GroupTicket.model_construct(id=1, vendor=vendor, price="50000", currency="PKR", sector="LHE-JED", legs=None)


def price(rules, channel="b2c", cost=5_000_000, currency="PKR", airline="PK301"):
    leg = type("Leg", (), {"direction": "outbound", "flight_number": airline})()
    with patch.object(rules_service, "_active_rules", lambda: rules), patch.object(view, "_legs", lambda _: [leg]), \
         patch.object(view.settings, "group_ticketing_markup_percent", None), patch.object(view.settings, "group_ticketing_markup_fixed_minor", 0):
        money = view.selling_price(GroupMoney(amount_minor=cost, currency=currency), ticket(), channel)
    return money.amount_minor if money else None


def test_group_price_gets_its_suppliers_rule_by_channel_and_airline():
    assert price([]) == 5_000_000
    rules = [rule(-100_000, supplier="skypass", product="groups", channel="b2b"), rule(50_000, supplier="skypass", product="groups", airline="PK")]
    assert price(rules, "b2c") == 5_050_000
    assert price(rules, "b2b") == 5_050_000  # the airline's rule is the more specific one
    assert price(rules, "b2b", airline="9P700") == 4_900_000 and price(rules, "b2c", airline="9P700") == 5_000_000
    assert price([rule(-100_000, supplier="al_haider", product="groups")]) == 5_000_000
    assert price([rule(-100_000, supplier="skypass", product="groups")], currency="USD") == 5_000_000


def test_a_group_rule_never_makes_the_price_zero_or_less():
    assert price([rule(-5_000_000, supplier="skypass", product="groups")]) is None
    assert price([rule(-9_000_000, supplier="skypass", product="groups")]) is None


@pytest.mark.parametrize("role,expected", [("agency_owner", -10_000), ("agency_staff", -10_000), ("staff", 0), ("website", 0)])
def test_flight_search_prices_by_who_searches(role, expected):
    from app.schemas.flights import FlightSearchRequest
    from tests.southair.fixtures import search_data

    request = FlightSearchRequest(origin="KHI", destination="LHE", departure_date="2026-12-10", adults=1)
    live_flights._sessions.clear()

    def selling(rules):
        with patch.object(rules_service, "_active_rules", lambda: rules):
            result = asyncio.run(live_flights.search(request, BackOfficeUser("u", role, NONE), client_factory=lambda: southair(search_data())))
        fares = [f for j in result.journeys for flight in j.flights for f in flight.fares if f.selling_price]
        sessions = list(live_flights._sessions.values())
        assert {ref.channel for ref in sessions[-1].fares.values()} == {"b2b" if role.startswith("agency") else "b2c"}
        return [f.selling_price.amount_minor for f in fares]

    plain, ruled = selling([]), selling([rule(-10_000, channel="b2b")])
    assert plain and [b - a for a, b in zip(plain, ruled)] == [expected] * len(plain)


def test_a_group_rule_can_be_a_percentage_of_the_listing_price():
    """Group suppliers send only a total: 5% of Rs 50,000 is Rs 2,500, on or off."""
    def percent(bp):
        return Rule("r", "skypass", None, None, 0, True, NOW, "groups", "both", "percent", bp, "total")
    assert price([percent(500)]) == 5_250_000
    assert price([percent(-500)]) == 4_750_000
    assert price([percent(-500)], currency="USD") == 5_000_000  # rules are in rupees only
