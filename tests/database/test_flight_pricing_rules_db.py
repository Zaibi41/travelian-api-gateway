"""Flight pricing rules (migration 0041) through the API: Super Admin only; create, list, edit, switch off and delete;
one rule per supplier, source and airline; a saved rule reaches the next search at once (the cache is cleared)."""

import pytest
from fastapi import FastAPI, HTTPException
from fastapi.testclient import TestClient
from sqlalchemy import text

from app.api.routes import flight_pricing as routes
from app.core.field_visibility import ALL, BackOfficeUser, require_super_admin
from app.services import flight_pricing_rules as pricing_rules, public_booking

ACTOR = "11111111-1111-4111-8111-111111111111"
ADMIN = BackOfficeUser(ACTOR, "super_admin", ALL)


def api(viewer=ADMIN):
    app = FastAPI()
    app.include_router(routes.router, prefix="/v1")
    if viewer is None:
        def deny():
            raise HTTPException(403, "Super Admin only.")
        app.dependency_overrides[require_super_admin] = deny
    else:
        app.dependency_overrides[require_super_admin] = lambda: viewer
    return TestClient(app)


@pytest.fixture
def db(database):
    connection, metadata, _ = database
    if not connection.execute(text("SELECT 1 FROM users WHERE id=:id"), {"id": ACTOR}).first():
        connection.execute(metadata.tables["users"].insert().values(id=ACTOR, cognito_issuer="https://t.invalid", cognito_sub="s"))
    pricing_rules.clear_cache()
    yield connection
    pricing_rules.clear_cache()


def test_create_list_edit_switch_off_and_delete(db):
    client = api()
    public_booking._flight_cache[("LHE", "KHI")] = (10**9, "cached search")
    public_booking._fares_by_date[("LHE", "KHI", "2026-12-05")] = (10**9, 1_000_000, "PKR")
    created = client.post("/v1/admin/flight-pricing/rules", json={"supplier": "sooperfare", "source": "pk", "airline_code": "pk", "amount_minor": -10_000})
    assert created.status_code == 201, created.text
    rule = created.json()
    assert (rule["supplier"], rule["source"], rule["airline_code"], rule["amount_minor"], rule["active"]) == ("sooperfare", "PK", "PK", -10_000, True)
    client.post("/v1/admin/flight-pricing/rules", json={"supplier": "southair", "amount_minor": 50_000})
    listed = client.get("/v1/admin/flight-pricing/rules").json()["rules"]
    assert public_booking._flight_cache == {} and public_booking._fares_by_date == {}  # the website's cached prices are dropped
    assert [(r["supplier"], r["amount_minor"]) for r in listed] == [("sooperfare", -10_000), ("southair", 50_000)]
    # The next search uses it at once.
    assert pricing_rules.adjustment("sooperfare", "PK", "PK", "PKR") == -10_000

    edited = client.put(f"/v1/admin/flight-pricing/rules/{rule['id']}", json={"supplier": "sooperfare", "source": "PK", "airline_code": "PK",
                                                                               "amount_minor": -20_000, "active": False})
    assert edited.status_code == 200 and edited.json()["amount_minor"] == -20_000 and edited.json()["active"] is False
    assert pricing_rules.adjustment("sooperfare", "PK", "PK", "PKR") == 0  # switched off
    assert db.scalar(text("SELECT updated_by_user_id FROM flight_pricing_rules WHERE id = :id"), {"id": rule["id"]}) == ACTOR

    deleted = client.delete(f"/v1/admin/flight-pricing/rules/{rule['id']}")
    assert deleted.status_code == 200 and deleted.json() == {"id": rule["id"], "deleted": True}
    assert client.delete(f"/v1/admin/flight-pricing/rules/{rule['id']}").status_code == 404
    assert [r["supplier"] for r in client.get("/v1/admin/flight-pricing/rules").json()["rules"]] == ["southair"]


def test_one_rule_per_supplier_source_and_airline(db):
    client = api()
    body = {"supplier": "sooperfare", "airline_code": "PK", "amount_minor": -10_000}
    assert client.post("/v1/admin/flight-pricing/rules", json=body).status_code == 201
    duplicate = client.post("/v1/admin/flight-pricing/rules", json={**body, "amount_minor": -5_000})
    assert duplicate.status_code == 409 and duplicate.headers["X-Error-Code"] == "duplicate_rule"
    # Another source, or any airline, is another rule.
    assert client.post("/v1/admin/flight-pricing/rules", json={**body, "source": "PK"}).status_code == 201
    assert client.post("/v1/admin/flight-pricing/rules", json={**body, "airline_code": None}).status_code == 201
    other = client.post("/v1/admin/flight-pricing/rules", json={"supplier": "kyte", "amount_minor": 10_000}).json()
    clash = client.put(f"/v1/admin/flight-pricing/rules/{other['id']}", json=body)
    assert clash.status_code == 409


@pytest.mark.parametrize("body", [
    {"supplier": "southair", "amount_minor": 0},
    {"supplier": "southair", "amount_minor": -10_050},
    {"supplier": "southair", "source": "PK", "amount_minor": -10_000},
    {"supplier": "nope", "amount_minor": -10_000},
])
def test_invalid_rules_are_refused_and_nothing_is_saved(db, body):
    assert api().post("/v1/admin/flight-pricing/rules", json=body).status_code == 422
    assert db.scalar(text("SELECT count(*) FROM flight_pricing_rules")) == 0


def test_super_admin_only(db):
    assert api(None).get("/v1/admin/flight-pricing/rules").status_code == 403
    assert api(None).get("/v1/admin/flight-pricing/suppliers").status_code == 403
    assert api(None).post("/v1/admin/flight-pricing/rules", json={"supplier": "southair", "amount_minor": -10_000}).status_code == 403
    assert db.scalar(text("SELECT count(*) FROM flight_pricing_rules")) == 0


def test_suppliers_list_names_sooperfares_sources(db):
    suppliers = api().get("/v1/admin/flight-pricing/suppliers").json()["suppliers"]
    assert [s["code"] for s in suppliers if s["product"] == "flights"] == ["southair", "sooperfare", "kyte", "hitit"]
    assert [s["code"] for s in suppliers if s["product"] == "groups"] == ["dhillu_sahi", "skypass", "al_haider", "al_ayyan", "fsd_ameer_e_millat"]
    sooperfare = suppliers[1]
    assert {s["code"] for s in sooperfare["sources"]} == {"PK", "PA", "PF", "ONEAPI", "Z8", "SABRE"}
    assert suppliers[0]["sources"] == [] and suppliers[2]["sources"] == []
    assert [s["code"] for s in suppliers if s["base_fare"]] == ["sooperfare"]  # the only one whose fares carry a base fare


def test_product_and_channel_are_part_of_the_rule_and_changes_are_audited(db):
    client = api()
    url = "/v1/admin/flight-pricing/rules"
    both = client.post(url, json={"supplier": "southair", "amount_minor": 10_000}).json()
    assert (both["product"], both["channel"]) == ("flights", "both")
    agencies = client.post(url, json={"supplier": "southair", "amount_minor": -10_000, "channel": "b2b"})
    assert agencies.status_code == 201  # another channel is another rule
    assert client.post(url, json={"supplier": "southair", "amount_minor": -10_000, "channel": "b2b"}).status_code == 409
    group = client.post(url, json={"product": "groups", "supplier": "skypass", "amount_minor": 20_000, "channel": "b2c"})
    assert group.status_code == 201 and group.json()["product"] == "groups"
    assert client.post(url, json={"product": "groups", "supplier": "southair", "amount_minor": 20_000}).status_code == 422
    assert client.post(url, json={"product": "hotels", "supplier": "southair", "amount_minor": 20_000}).status_code == 422
    assert client.put(f"{url}/{both['id']}", json={"supplier": "southair", "amount_minor": 30_000, "channel": "b2c"}).json()["channel"] == "b2c"
    assert client.delete(f"{url}/{both['id']}").status_code == 200
    rows = db.execute(text("SELECT action, actor_user_id, before, after FROM finance_audit_log WHERE entity_type='pricing_rule' AND entity_id=:i ORDER BY id"), {"i": both["id"]}).all()
    assert [r[0] for r in rows] == ["pricing_rule_added", "pricing_rule_changed", "pricing_rule_deleted"]
    assert all(r[1] == ACTOR for r in rows) and rows[1][2]["amount_minor"] == 10_000 and rows[1][3]["amount_minor"] == 30_000 and rows[2][3] is None


def test_a_percentage_rule_on_the_base_or_the_total_is_saved_and_applied(db):
    client = api()
    url = "/v1/admin/flight-pricing/rules"
    base = client.post(url, json={"supplier": "sooperfare", "kind": "percent", "percent_bp": -500, "basis": "base"})
    assert base.status_code == 201, base.text
    saved = base.json()
    assert (saved["kind"], saved["percent_bp"], saved["basis"], saved["amount_minor"]) == ("percent", -500, "base", 0)
    # 5% off the base fare when one is known; nothing without one (never of the total, travelian#300).
    assert pricing_rules.adjustment("sooperfare", "PK", "PK", "PKR", cost_minor=2_000_000, base_minor=1_000_000) == -50_000
    assert pricing_rules.adjustment("sooperfare", "PK", "PK", "PKR", cost_minor=2_000_000) == 0

    changed = client.put(f"{url}/{saved['id']}", json={"supplier": "sooperfare", "kind": "fixed", "amount_minor": 50_000, "basis": "base"})
    assert changed.status_code == 200 and (changed.json()["kind"], changed.json()["percent_bp"], changed.json()["basis"]) == ("fixed", None, "total")
    assert pricing_rules.adjustment("sooperfare", "PK", "PK", "PKR", cost_minor=2_000_000) == 50_000
    audit = db.execute(text("SELECT before, after FROM finance_audit_log WHERE entity_id = :id AND action = 'pricing_rule_changed'"),
                       {"id": saved["id"]}).mappings().one()
    assert (audit["before"]["kind"], audit["before"]["percent_bp"], audit["after"]["kind"]) == ("percent", -500, "fixed")

    group = client.post(url, json={"product": "groups", "supplier": "skypass", "kind": "percent", "percent_bp": 250})
    assert group.status_code == 201 and group.json()["basis"] == "total"
    assert client.post(url, json={"product": "groups", "supplier": "al_haider", "kind": "percent", "percent_bp": 250,
                                  "basis": "base"}).status_code == 422


@pytest.mark.parametrize("body", [
    {"supplier": "southair", "kind": "percent", "percent_bp": 0},
    {"supplier": "southair", "kind": "percent"},
    {"supplier": "southair", "kind": "percent", "percent_bp": 5001},
    {"supplier": "southair", "kind": "percent", "percent_bp": 500, "basis": "net"},
])
def test_invalid_percentage_rules_are_refused_and_nothing_is_saved(db, body):
    assert api().post("/v1/admin/flight-pricing/rules", json=body).status_code == 422
    assert db.scalar(text("SELECT count(*) FROM flight_pricing_rules")) == 0


def test_the_database_refuses_a_percentage_mixed_with_an_amount(db):
    from sqlalchemy.exc import IntegrityError

    with pytest.raises(IntegrityError):
        with db.begin_nested():
            db.execute(text("INSERT INTO flight_pricing_rules (id, product, channel, supplier, amount_minor, active, kind, percent_bp, basis)"
                            " VALUES ('x', 'flights', 'both', 'southair', 10000, true, 'percent', 500, 'total')"))
    with pytest.raises(IntegrityError):
        with db.begin_nested():
            db.execute(text("INSERT INTO flight_pricing_rules (id, product, channel, supplier, amount_minor, active, kind, percent_bp, basis)"
                            " VALUES ('y', 'groups', 'both', 'skypass', 0, true, 'percent', 500, 'base')"))
