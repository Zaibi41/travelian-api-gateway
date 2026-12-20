"""Frontend issue 379 on the real app (migration 0066): the Pricing tab's endpoints, who may use them, the audit trail,
an agency's group hold and wallet charge at the agency's price, and a release that runs before the migration."""

from decimal import Decimal
from unittest.mock import patch

import pytest
from alembic import command
from fastapi.testclient import TestClient
from sqlalchemy import text

from app.core.agency_user import resolve_agency_viewer
from app.core.authentication import require_authenticated_user
from app.core.config import settings
from app.core.field_visibility import SEARCH_ROLES, _back_office_user
from app.db import agency_wallets
from app.main import app
from app.services import agency_pricing
from tests.database.test_agency_access_db import add, member
from tests.database.test_agency_admin_db import person
from tests.database.test_group_holds import VENDOR, inventory, place, provider, request  # noqa: F401 - fixture

pytestmark = [pytest.mark.module_access, pytest.mark.agency_access]

RULE = {"product": "groups", "supplier": VENDOR, "direction": "discount", "kind": "fixed", "amount_minor": 100_000}


@pytest.fixture(autouse=True)
def fresh_rules():
    agency_pricing.clear_cache()
    yield
    agency_pricing.clear_cache()


@pytest.fixture
def admin(database):
    connection, _, _ = database
    identity, user_id = person(connection, "price-admin", 5, "price-admin@example.invalid")
    app.dependency_overrides[require_authenticated_user] = lambda: identity
    try:
        yield TestClient(app), connection, identity
    finally:
        app.dependency_overrides.pop(require_authenticated_user, None)


def url(agency, rule_id=None):
    return f"/v1/admin/agencies/{agency}/pricing-rules" + (f"/{rule_id}" if rule_id else "")


def audited(connection):
    return connection.execute(text("SELECT action, entity_type, entity_id, actor_user_id, before, after FROM finance_audit_log"
                                   " WHERE action LIKE 'agency_pricing%' ORDER BY id")).all()


def test_add_change_delete_are_listed_and_audited(admin):
    http, connection, _ = admin
    agency = add(http, "One")
    made = http.post(url(agency), json=RULE)
    assert made.status_code == 201, made.text
    rule = made.json()
    assert rule["created_by"] and rule["created_at"] and rule["active"]
    assert "no margin" in rule["warning"]  # no group markup and no global rule in this test
    listed = http.get(url(agency)).json()
    assert [r["id"] for r in listed["rules"]] == [rule["id"]]
    assert {p["product"] for p in listed["providers"]} == {"flights", "groups", "hotels"}
    assert http.post(url(agency), json=RULE).status_code == 409  # the same scope on the same days
    later = {**RULE, "starts_on": "2030-01-01"}
    assert http.put(url(agency, rule["id"]), json={**RULE, "ends_on": "2029-12-31"}).status_code == 200
    assert http.post(url(agency), json=later).status_code == 201
    assert http.post(url(agency), json={**RULE, "amount_minor": 150}).status_code == 422
    assert http.post(url("missing"), json=RULE).status_code == 404
    assert http.delete(url(agency, rule["id"])).status_code == 200
    assert http.delete(url(agency, rule["id"])).status_code == 404
    rows = audited(connection)
    assert [r.action for r in rows] == ["agency_pricing_rule_added", "agency_pricing_rule_changed", "agency_pricing_rule_added",
                                        "agency_pricing_rule_deleted"]
    assert all(r.entity_type == "agency" and r.entity_id == agency and r.actor_user_id for r in rows)
    assert rows[1].before["ends_on"] is None and rows[1].after["ends_on"] == "2029-12-31" and rows[3].after is None


def test_only_cost_and_margin_and_supplier_name_holders(admin):
    http, connection, admin_identity = admin
    agency = add(http, "One")
    owner = member(connection, agency, "price-owner", 2)
    staff, staff_id = person(connection, "price-staff", 4)
    connection.execute(text("INSERT INTO role_module_access (role_id, module, level) VALUES (4, 'b2b', 'edit')"
                            " ON CONFLICT (role_id, module) DO UPDATE SET level = 'edit'"))

    def status(identity):
        app.dependency_overrides[require_authenticated_user] = lambda: identity
        return http.get(url(agency)).status_code, http.post(url(agency), json=RULE).status_code

    assert status(owner) == (403, 403) and status(staff) == (403, 403)
    connection.execute(text("INSERT INTO user_permissions (user_id, permission, reason) VALUES (:u, 'see_cost_and_margin', 'test')"), {"u": staff_id})
    assert status(staff) == (403, 403)
    connection.execute(text("INSERT INTO user_permissions (user_id, permission, reason) VALUES (:u, 'see_supplier_names', 'test')"), {"u": staff_id})
    assert status(staff) == (200, 201)


def test_an_agency_holds_and_is_charged_its_own_price(admin, provider):
    http, connection, _ = admin
    one, two = add(http, "One"), add(http, "Two")
    owners = [member(connection, agency, f"price-{i}", 2) for i, agency in enumerate((one, two))]
    assert http.post(url(one), json=RULE).status_code == 201
    for agency in (one, two):
        assert http.put(f"/v1/admin/agencies/{agency}/access/{VENDOR}", json={"allowed": True}).status_code == 200
    viewers = [resolve_agency_viewer(identity) for identity in owners]
    # The search and price-check routes sign agencies in the other way: the same agency is priced there too.
    assert _back_office_user(owners[0], SEARCH_ROLES).pricing_agency_id == one
    second = {"document_number": "XY1111111"}
    held = [place(viewers[0]), place(viewers[1], req=request(passengers=[
        {**p, **second, "first_name": name, "document_number": number} for p, name, number in
        zip(request().model_dump(mode="json")["passengers"], ("Omar", "Hina"), ("XY1111111", "XY2222222"))], **second))]
    totals = [connection.scalar(text("SELECT total_minor FROM bookings WHERE reference = :r"), {"r": view.booking_id}) for view in held]
    # Rs 100,000 + 5% group markup per adult, two adults; agency One Rs 1,000 less each
    assert totals == [2 * 10_400_000, 2 * 10_500_000]
    for i in (1, 2):
        connection.execute(text("INSERT INTO agency_wallet_entries (id, agency_id, kind, amount_minor, reason, occurred_at)"
                                " VALUES (gen_random_uuid()::text, :a, 'adjustment', 50000000, 'test funds', now())"), {"a": (one, two)[i - 1]})
    paid, _, _ = agency_wallets.pay_booking(one, held[0].booking_id, viewers[0].user_id)
    assert paid == totals[0]


def test_before_the_migration_prices_are_unchanged_and_the_tab_says_unavailable(database, admin, provider):
    http, connection, _ = admin
    agency = add(http, "One")
    owner = member(connection, agency, "price-owner", 2)
    assert http.put(f"/v1/admin/agencies/{agency}/access/{VENDOR}", json={"allowed": True}).status_code == 200
    command.downgrade(database[2], "0065_agency_provider_access")
    assert http.get(url(agency)).status_code == 503
    assert http.post(url(agency), json=RULE).status_code == 503
    held = place(resolve_agency_viewer(owner))
    assert connection.scalar(text("SELECT total_minor FROM bookings WHERE reference = :r"), {"r": held.booking_id}) == 2 * 10_500_000
    command.upgrade(database[2], "head")
    assert http.get(url(agency)).status_code == 200
