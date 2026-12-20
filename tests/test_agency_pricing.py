"""Frontend issue 379: per-agency pricing rules. With no rule for an agency every price is what it was; a rule changes only
that agency's prices, after the global rules, never below the cost on a discount, and is the same at search, reprice
and hold."""

from datetime import date, timedelta
from decimal import Decimal
from unittest.mock import patch

import pytest

from app.core.config import settings
from app.db.agency_pricing_rules import AgencyRule, clean
from app.db.flight_pricing_rules import RuleRefused
from app.services import agency_pricing, hotel_search, live_flights
from app.services.flight_pricing_rules import Adjust
from app.services import group_ticketing_view as group_view
from app.services.group_ticketing_view import GroupMoney, selling_price

from tests.sooperfare.test_agency_visibility import run_reprice, run_search
from tests.test_flight_pricing_rules import pct, rules  # noqa: F401 - fixture

A, B = "agency-a", "agency-b"


def agency_rule(agency=A, direction="discount", percent=None, rupees=None, basis="total", supplier=None, airline=None,
                product="flights", **extra):
    return AgencyRule(id=f"{agency}-{product}-{supplier}-{airline}", agency_id=agency, product=product, supplier=supplier,
                      airline_code=airline, direction=direction, kind="percent" if percent else "fixed",
                      amount_minor=0 if percent else rupees * 100, percent_bp=int(percent * 100) if percent else None, basis=basis, **extra)


@pytest.fixture
def own(monkeypatch):
    """The active agency rules of a test."""
    current: list[AgencyRule] = []
    agency_pricing.clear_cache()
    monkeypatch.setattr(agency_pricing, "_active_rules", lambda: current)
    hits: list[str] = []
    monkeypatch.setattr(agency_pricing.store, "mark_floor_hit", hits.append)
    current_hits = hits
    yield current, current_hits
    agency_pricing.clear_cache()


def parts(rule):
    return ((rule, Decimal(1)),)


# ---------- the price arithmetic ----------

COSTS = (100, 45_770, 99_999, 1_000_000, 2_800_050)


@pytest.mark.parametrize("cost", COSTS)
@pytest.mark.parametrize("global_minor", (-10_000_000, -60_000, -100, 0, 100, 50_000))
def test_without_an_agency_rule_the_flight_price_is_the_old_formula(cost, global_minor):
    for percent, fixed in ((Decimal(0), 0), (Decimal("2"), 50_000)):
        with patch.object(settings, "flight_markup_percent", percent), patch.object(settings, "flight_markup_fixed_minor", fixed):
            old = max(live_flights._whole_rupees_up(Decimal(cost) * (1 + percent / 100) + fixed + global_minor), 100)
            assert live_flights.sell(cost, global_minor) == old
            assert live_flights.sell(cost, Adjust()) == live_flights.sell(cost)


def test_one_percent_of_the_base_fare_is_exactly_that_much_less():
    one = agency_rule(percent=1, basis="base")
    assert agency_pricing.apply(2_000_000, 1_700_000, parts(one), base_minor=1_500_000) == 2_000_000 - 15_000
    # no base fare from the supplier: of the total fare instead
    assert agency_pricing.apply(2_000_000, 1_700_000, parts(one)) == 2_000_000 - 17_000


def test_a_discount_stops_at_the_cost_and_is_noted(own):
    _, hits = own
    big = agency_rule(rupees=5_000)
    assert agency_pricing.apply(1_100_000, 1_000_050, parts(big)) == 1_000_100  # cost, up to a whole rupee
    assert agency_pricing.apply(1_100_000, 1_000_050, parts(big)) == 1_000_100 and hits == [big.id]  # noted once an hour
    # already below cost through a global rule: not lowered further, and never raised
    assert agency_pricing.apply(900_000, 1_000_000, parts(big)) == 900_000
    assert agency_pricing.apply(900_000, 1_000_000, parts(agency_rule(direction="markup", rupees=50))) == 905_000


def test_only_the_agency_in_the_dates_and_the_most_specific_rule(own):
    current, _ = own
    today = agency_pricing.today()
    anywhere = agency_rule(rupees=1, supplier="southair")
    airline = agency_rule(rupees=2, airline="PF")
    both = agency_rule(rupees=3, supplier="southair", airline="PF")
    current[:] = [anywhere, airline, both]
    match = lambda *args: agency_pricing.matching(*args, "PKR")  # noqa: E731
    assert match(A, "flights", "southair", "PF") is both
    assert match(A, "flights", "sooperfare", "PF") is airline
    assert match(A, "flights", "southair", "PA") is anywhere
    assert match(A, "flights", "kyte", "PA") is None and match(B, "flights", "southair", "PF") is None
    assert match(None, "flights", "southair", "PF") is None and match(A, "groups", "southair", "PF") is None
    assert agency_pricing.matching(A, "flights", "southair", "PF", "EUR") is None
    for starts, ends, applies in ((today, today, True), (today + timedelta(1), None, False), (None, today - timedelta(1), False)):
        current[:] = [agency_rule(rupees=1, airline="PF", starts_on=starts, ends_on=ends)]
        assert bool(match(A, "flights", "southair", "PF")) is applies, (starts, ends)
    current[:] = [agency_rule(rupees=1, airline="PF", active=False)]
    assert match(A, "flights", "southair", "PF") is None


def test_rules_that_cannot_be_read_change_nothing(monkeypatch):
    agency_pricing.clear_cache()

    def missing():
        raise RuntimeError('relation "agency_pricing_rules" does not exist')

    monkeypatch.setattr(agency_pricing.store, "list_active", missing)
    assert agency_pricing.matching(A, "flights", "southair", "PF", "PKR") is None and not agency_pricing.has_rules(A, "flights")
    agency_pricing.clear_cache()


def test_what_a_rule_must_have():
    good = dict(product="flights", supplier=None, airline_code="pf", direction="discount", kind="percent", amount_minor=None,
                percent_bp=100, basis="base", starts_on=None, ends_on=None, active=True)
    assert clean(**good)["airline_code"] == "PF"
    for bad in (dict(airline_code=None), dict(product="groups", supplier="skypass"), dict(product="hotels", basis="total"),
                dict(percent_bp=0), dict(percent_bp=5001), dict(kind="fixed", amount_minor=150), dict(direction="free"),
                dict(supplier="ratehawk"), dict(starts_on=date(2027, 1, 2), ends_on=date(2027, 1, 1))):
        with pytest.raises(RuleRefused):
            clean(**{**good, **bad})


# ---------- group fares and hotels ----------

def group_price(agency):
    from tests.test_pricing_channels import ticket

    with patch.object(group_view, "_legs", lambda _: []):
        return selling_price(GroupMoney(amount_minor=5_000_000, currency="PKR"), ticket(), "b2b", agency)


def test_group_and_hotel_prices_change_only_with_the_agencys_rule(own):
    current, _ = own
    from tests.test_pricing_channels import ticket

    with patch.object(settings, "group_ticketing_markup_percent", Decimal("10")), patch.object(settings, "hotel_markup_percent", Decimal("10")):
        hotel = lambda agency, **kw: hotel_search.price(Decimal("100"), "USD", Decimal("280"), agency_id=agency, supplier="hotelbeds", **kw)  # noqa: E731
        before = (group_price(None), hotel(None))
        assert (group_price(A), hotel(A)) == before
        current[:] = [agency_rule(percent=2, product="groups", supplier=ticket().vendor),
                      agency_rule(percent=2, product="hotels", supplier="hotelbeds")]
        assert (group_price(B), hotel(B)) == before and (group_price(None), hotel(None)) == before
        assert group_price(A).amount_minor == before[0].amount_minor - 100_000  # 2% of the supplier's Rs 50,000
        assert hotel(A).selling_minor == before[1].selling_minor - 56_000  # 2% of the supplier's Rs 28,000
        current[:] = [agency_rule(rupees=100_000, product="groups", supplier=ticket().vendor),
                      agency_rule(rupees=100_000, product="hotels", supplier="hotelbeds")]
        assert group_price(A).amount_minor == 5_000_000 and hotel(A).selling_minor == 2_800_000  # at cost, no lower
        assert hotel(A, min_selling=Decimal("105")).selling_minor == 2_940_000  # nor below the hotel's own minimum


# ---------- flights through the real routes (SooperFare's AirSial and Airblue answers, Southair's) ----------

def as_agency(monkeypatch, agency):
    from app.db import agency_access

    monkeypatch.setattr(agency_access, "agency_of_user", lambda connection, user_id: agency)


def fares_of(response):
    """flight number -> fare prices, without the random ids."""
    assert response.status_code == 200, response.text
    return {(flight["flight_number"], flight["departure_local"]): [{k: v for k, v in fare.items() if k != "id"} for fare in flight["fares"]]
            for journey in response.json()["journeys"] for flight in journey["flights"]}


def search(monkeypatch, agency, role="agency_owner", provider="PF"):
    as_agency(monkeypatch, agency)
    return fares_of(run_search(monkeypatch, role, provider=provider)[1])


@pytest.fixture
def margin():
    with patch.object(settings, "flight_markup_fixed_minor", 500_000):  # room for a discount above the cost
        yield


def test_with_no_rule_an_agency_sees_exactly_the_same_results(monkeypatch, own, rules, margin):
    current, _ = own
    rules.append(pct("sooperfare", -3))  # with a global rule too
    before = search(monkeypatch, None)
    assert search(monkeypatch, A) == before
    current.append(agency_rule(B, rupees=500, airline="PF"))
    assert search(monkeypatch, A) == before


def test_one_percent_off_airsial_base_fare_for_one_agency(monkeypatch, own, margin):
    current, _ = own
    before = search(monkeypatch, A)
    current.append(agency_rule(percent=1, basis="base", airline="PF"))
    after = search(monkeypatch, A)
    assert search(monkeypatch, B) == before
    changed = 0
    for key, fares in before.items():
        for old, new in zip(fares, after[key]):
            if not key[0].startswith("PF"):
                assert new == old
                continue
            base = old["base_total"]["amount_minor"]  # one adult
            off = int((Decimal(base) / 10_000).quantize(Decimal("1"), "ROUND_HALF_UP")) * 100
            assert off > 0 and new["total_price"]["amount_minor"] == old["total_price"]["amount_minor"] - off
            assert new["base_total"] == old["base_total"] and "saving" not in new  # the agency is not told about its rule
            assert set(new) == set(old)
            changed += 1
    assert changed


def test_reprice_has_the_search_price(monkeypatch, own, margin):
    current, _ = own
    current.append(agency_rule(rupees=300, supplier="sooperfare"))
    as_agency(monkeypatch, A)
    shown = fares_of(run_search(monkeypatch, "agency_owner", provider="PA")[1])
    price = next(fares for key, fares in shown.items() if key[0] == "PA400")[0]["total_price"]["amount_minor"]
    priced = run_reprice(monkeypatch, "agency_owner")
    assert priced.status_code == 200, priced.text
    as_agency(monkeypatch, B)
    other = run_reprice(monkeypatch, "agency_owner").json()["selling_total"]["amount_minor"]
    body = priced.json()
    assert body["selling_total"]["amount_minor"] == body["old_total"]["amount_minor"] == other - 30_000
    assert price == next(fares for key, fares in search(monkeypatch, B, provider="PA").items() if key[0] == "PA400")[0]["total_price"]["amount_minor"] - 30_000


def test_an_agencys_southair_search_reprice_and_hold_have_one_price(own, margin):
    """The wallet is charged the booking's total, so the hold's total is what the ledger gets."""
    import asyncio
    from unittest.mock import MagicMock

    from app.core.agency_user import AgencyViewer
    from app.core.field_visibility import NONE
    from app.db import bookings as booking_store
    from app.schemas.flights import FlightSearchRequest
    from app.services import flight_holds
    from tests.southair.test_hold import BOOKED, fake_client, hold_request

    current, _ = own
    live_flights._sessions.clear()
    live_flights._quotes.clear()
    viewer = AgencyViewer("u2", "agency_owner", NONE, frozenset(), agency_id=A, providers=frozenset({"southair"}))
    request = FlightSearchRequest(origin="KHI", destination="MUX", departure_date="2026-11-27", adults=1)
    client = fake_client(booking=BOOKED)

    async def shown():
        view = await live_flights.search(request, viewer, client_factory=lambda: client)
        flight = next(f for f in view.journeys[0].flights if f.flight_number == "MM112")
        return view, flight.fares[0]

    with patch.object(live_flights.sooperfare, "configured", lambda: False):
        normal = asyncio.run(shown())[1].total_price.amount_minor
        current.append(agency_rule(rupees=300, airline="MM"))
        view, fare = asyncio.run(shown())
        assert fare.total_price.amount_minor == normal - 30_000
        priced = asyncio.run(live_flights.reprice(view.search_id, [fare.id], viewer, client_factory=lambda: client))
        assert priced.selling_total.amount_minor == normal - 30_000 and not priced.price_changed
        hold = hold_request(total=normal - 30_000).model_copy(update={"quote_id": priced.quote_id})
        save = MagicMock(return_value="TRV-ABC123")
        with patch.object(settings, "southair_booking_enabled", True), patch.object(flight_holds.supplier_bookings, "save_hold", save), \
             patch.object(booking_store, "stamp_agency", lambda *_: None):
            asyncio.run(flight_holds.hold(hold, viewer, client_factory=lambda: client))
    assert save.call_args.kwargs["selling_total_minor"] == normal - 30_000
    assert [t.selling_minor for t in save.call_args.kwargs["travelers"]] == [normal - 30_000]
