"""gateway#106: group pricing rules by route, airline, supplier and channel (migration 0093). The selling price is the
listing price plus the group markup setting, plus the one matching rule; with no matching rule it is what it was."""

import asyncio
from decimal import Decimal
from unittest.mock import AsyncMock, patch

import pytest
from alembic import command
from sqlalchemy import text

from app.api.routes import flight_pricing as routes
from app.schemas.group_ticketing import GroupInventory, GroupLeg, GroupTicket
from app.services import flight_pricing_rules as pricing_rules, group_calendar, group_ticketing_view as view
from app.services.group_ticketing import route_of
from tests.database.test_flight_pricing_rules_db import ACTOR, api, db  # noqa: F401 - db is a fixture
from tests.database.test_group_holds import VENDOR, inventory, place, provider, request  # noqa: F401 - provider is a fixture

URL = "/v1/admin/flight-pricing/rules"
BEFORE = "0092_account_deactivated_by"
GROUP = {"product": "groups", "supplier": VENDOR, "amount_minor": 100_000}


def created(client, **body):
    response = client.post(URL, json={**GROUP, **body})
    assert response.status_code == 201, response.text
    return response.json()


def prices(channel="b2c"):
    """Per adult for the ISB - JED test fare: search and calendar, which must agree."""
    from datetime import date

    stock = inventory()
    shown = view.ticket_view(stock[0].tickets[0], view.FieldVisibility(False, False), channel).selling_price.amount_minor
    calendar = group_calendar.build(stock, "ISB", "JED", 1, date(2026, 11, 22), channel=channel)
    assert calendar.days[0].lowest_price.amount_minor == shown
    return shown


def test_route_and_airline_decide_which_rule_applies_alone(db):  # noqa: F811
    client = api()
    ticket = inventory()[0].tickets[0]
    ticket.legs = [GroupLeg(direction="outbound", flight_number="9P 750", origin="ISB", destination="JED")]
    assert route_of(ticket) == "ISB-JED"

    def added(channel="b2c"):
        return view.pricing_rule(ticket, "PKR", channel, 10_000_000)

    assert added() == 0
    created(client, amount_minor=10_000)
    assert added() == 10_000
    created(client, amount_minor=11_000, channel="b2b")
    assert (added(), added("b2b")) == (10_000, 11_000)              # the single channel beats Both
    created(client, amount_minor=20_000, route="isb - jed")
    assert (added(), added("b2b")) == (20_000, 20_000)              # a route beats the whole supplier
    created(client, amount_minor=30_000, airline_code="9P")
    assert added() == 30_000                                        # an airline beats a route
    created(client, amount_minor=40_000, airline_code="9P", route="ISB-JED")
    assert added() == 40_000                                        # airline and route together beat both
    ticket.legs = [GroupLeg(direction="outbound", flight_number="PK 741", origin="LHE", destination="JED")]
    assert added() == 10_000                                        # another route and airline
    assert db.scalar(text("SELECT count(*) FROM flight_pricing_rules")) == 5


@pytest.mark.parametrize("sector,expected", [("LHE - JED", "LHE-JED"), ("lhe-jed-lhe", "LHE-JED"), ("ISB - MCT - JED", "ISB-JED"),
                                             ("ISLAMABAD TO RIYADH", None), (None, None)])
def test_route_from_the_sector_when_the_supplier_sends_no_flights(sector, expected):
    assert route_of(GroupTicket(vendor=VENDOR, sector=sector)) == expected


def test_a_return_fare_is_matched_on_its_outbound_route():
    legs = [GroupLeg(direction="outbound", origin="LHE", destination="MCT"), GroupLeg(direction="outbound", origin="MCT", destination="JED"),
            GroupLeg(direction="return", origin="JED", destination="LHE")]
    assert route_of(GroupTicket(vendor=VENDOR, sector="LHE - JED - LHE", legs=legs)) == "LHE-JED"


def test_without_a_matching_rule_the_price_is_the_markup_setting_alone(db):  # noqa: F811
    with patch.object(view.settings, "group_ticketing_markup_percent", Decimal("5")), patch.object(view.settings, "group_ticketing_markup_fixed_minor", 12_345):
        before = prices()
        assert before == 10_512_400  # 100,000 + 5% + Rs 123.45, up to a rupee
        client = api()
        created(client, route="LHE-DXB")
        created(client, airline_code="PK")
        created(client, channel="b2b")
        created(client, supplier="skypass")
        assert prices() == before
        created(client, route="ISB-JED", amount_minor=-50_000)
        assert prices() == before - 50_000  # the rule is added on top of the setting


def test_the_hold_charges_the_price_search_showed_and_keeps_it(provider, database):  # noqa: F811
    connection, _, _ = database
    pricing_rules.clear_cache()
    rule = created(api(), route="ISB-JED")
    booked = place()
    assert booked.price_per_adult.amount_minor == 10_600_000  # 100,000 + 5% + Rs 1,000
    with patch.object(view.settings, "group_ticketing_markup_percent", Decimal("5")), patch.object(view.settings, "group_ticketing_markup_fixed_minor", 0):
        assert prices() == booked.price_per_adult.amount_minor
    api().delete(f"{URL}/{rule['id']}")
    assert connection.scalar(text("SELECT total_minor FROM bookings WHERE reference = :r"), {"r": booked.booking_id}) == 21_200_000
    pricing_rules.clear_cache()


def test_route_is_saved_audited_kept_and_unique(db):  # noqa: F811
    client = api()
    rule = created(client, route="ISB-JED")
    assert rule["route"] == "ISB-JED"
    assert client.post(URL, json={**GROUP, "route": "ISB-JED"}).status_code == 409
    assert created(client, route="JED-ISB")["route"] == "JED-ISB"  # the other direction is another route
    created(client)  # and all routes
    # An update that says nothing of the route (the Flights tab) keeps it; null is all routes.
    kept = client.put(f"{URL}/{rule['id']}", json={**GROUP, "amount_minor": 30_000})
    assert kept.status_code == 200 and (kept.json()["route"], kept.json()["amount_minor"]) == ("ISB-JED", 30_000)
    assert client.put(f"{URL}/{rule['id']}", json={**GROUP, "route": "LHE-JED"}).json()["route"] == "LHE-JED"
    assert client.put(f"{URL}/{rule['id']}", json={**GROUP, "route": None}).status_code == 409  # "all routes" exists
    rows = db.execute(text("SELECT before, after, actor_user_id FROM finance_audit_log WHERE entity_id = :i ORDER BY id"), {"i": rule["id"]}).all()
    assert rows[0][1]["route"] == "ISB-JED" and (rows[2][0]["route"], rows[2][1]["route"]) == ("ISB-JED", "LHE-JED")
    assert all(row[2] == ACTOR for row in rows)


@pytest.mark.parametrize("body", [{**GROUP, "route": "ISB"}, {**GROUP, "route": "ISBJED"},
                                  {"supplier": "southair", "amount_minor": 100_000, "route": "ISB-JED"}])
def test_invalid_routes_are_refused(db, body):  # noqa: F811
    assert api().post(URL, json=body).status_code == 422
    assert db.scalar(text("SELECT count(*) FROM flight_pricing_rules")) == 0


def test_routes_offered_now_for_super_admin_only(db):  # noqa: F811
    stock = inventory() + [GroupInventory(id="t", vendor="travelian_test", sector="AAA - BBB",
                                          tickets=[GroupTicket(vendor="travelian_test", sector="AAA - BBB")])]
    with patch.object(routes, "fetch_all_group_inventory", AsyncMock(return_value=stock)):
        assert api().get("/v1/admin/flight-pricing/group-routes").json() == {"routes": ["ISB-JED"]}
        assert api(None).get("/v1/admin/flight-pricing/group-routes").status_code == 403


def test_everything_but_a_route_rule_works_before_the_migration(database, db):  # noqa: F811
    connection, _, config = database
    command.downgrade(config, BEFORE)
    pricing_rules.clear_cache()
    client = api()
    rule = created(client)
    assert rule["route"] is None and prices() > 10_000_000
    assert client.get(URL).json()["rules"][0]["id"] == rule["id"]
    assert client.put(f"{URL}/{rule['id']}", json={**GROUP, "amount_minor": 20_000, "route": None}).status_code == 200
    for response in (client.post(URL, json={**GROUP, "supplier": "skypass", "route": "ISB-JED"}),
                     client.put(f"{URL}/{rule['id']}", json={**GROUP, "route": "ISB-JED"})):
        assert response.status_code == 503 and response.headers["X-Error-Code"] == "route_not_ready", response.text
    command.upgrade(config, "head")
    assert [r["route"] for r in client.get(URL).json()["rules"]] == [None]
    assert created(client, route="ISB-JED")["route"] == "ISB-JED"
    assert connection.scalar(text("SELECT amount_minor FROM flight_pricing_rules WHERE id = :i"), {"i": rule["id"]}) == 20_000


def test_website_and_agency_searches_show_their_channels_rule_and_no_cost(db):  # noqa: F811
    from app.api.routes.group_ticketing import GroupSearchRequest, search_for
    from app.core.field_visibility import NONE
    from app.services import public_booking

    client = api()
    created(client, route="ISB-JED", channel="b2c")
    created(client, route="ISB-JED", channel="b2b", amount_minor=-200_000)
    body = GroupSearchRequest(origin="ISB", destination="JED")

    async def searches():
        with patch.object(public_booking, "cached_inventory", AsyncMock(return_value=inventory())), \
             patch("app.api.routes.group_ticketing.fetch_all_group_inventory", AsyncMock(return_value=inventory())):
            website = await public_booking._search("ISB", "JED", None, 1)
            agency = await search_for(body, NONE, "b2b")
        return website["data"][0]["tickets"][0], agency.data[0].tickets[0].model_dump(exclude_none=True)

    with patch.object(view.settings, "group_ticketing_markup_percent", None), \
         patch.object(view.settings, "group_ticketing_markup_fixed_minor", None):
        website, agency = asyncio.run(searches())
    assert website["selling_price"]["amount_minor"] == 10_100_000 and agency["selling_price"]["amount_minor"] == 9_800_000
    for shown in (website, agency):
        assert not {"supplier", "supplier_cost", "pnr", "group_source"} & set(shown)


def test_an_all_suppliers_rule_applies_only_where_the_supplier_has_none(db):  # noqa: F811
    client = api()
    ticket = inventory()[0].tickets[0]
    ticket.legs = [GroupLeg(direction="outbound", flight_number="9P 750", origin="ISB", destination="JED")]

    def added(channel="b2c"):
        return view.pricing_rule(ticket, "PKR", channel, 10_000_000)

    created(client, supplier="all", amount_minor=-25_000)
    created(client, supplier="all", amount_minor=-30_000, route="ISB-JED", airline_code="9P", channel="b2b")
    assert (added(), added("b2b")) == (-25_000, -30_000)
    created(client, amount_minor=50_000)                            # the supplier's own rule, even a less specific one
    assert (added(), added("b2b")) == (50_000, 50_000)
    assert client.post(URL, json={**GROUP, "supplier": "all", "amount_minor": 100}).status_code == 409
    assert client.post(URL, json={"product": "flights", "supplier": "all", "amount_minor": 100}).status_code == 422
