"""Zaibi41/travelian#333: passengers with one name on the passport. The passport name is saved as it is (never FNU or
LNU); the ticket name is made when booking from each airline's rule, shown for staff to confirm, and stops without a rule."""

from datetime import date
from types import SimpleNamespace

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.api.routes import saved_people as routes, ticket_names as names_routes
from app.core.field_visibility import require_back_office
from app.db import ticket_name_rules
from app.schemas.live_flights import HoldRequest
from app.services import flight_holds, live_flights, ticket_names
from tests.database.test_saved_people import ADMIN, STAFF, api, db, passport, person  # noqa: F401 - fixture

CUSTOMER = {"title": "MISS", "date_of_birth": "1990-01-31", "nationality": "PAK"}


def rules_api(viewer=ADMIN):
    app = FastAPI()
    app.include_router(names_routes.router, prefix="/v1")
    app.include_router(names_routes.preview_router, prefix="/v1")
    app.dependency_overrides[require_back_office] = lambda: viewer
    return TestClient(app)


def ref(code, origin="LHE", destination="DXB"):
    return SimpleNamespace(segment={"airline_code": code, "origin": origin, "destination": destination})


def quote(*refs):
    legs = [SimpleNamespace(origin=refs[0].segment["origin"], destination=refs[-1].segment["destination"], departure_date=date(2027, 3, 1))]
    return SimpleNamespace(refs=list(refs), request=SimpleNamespace(trip_legs=lambda: legs))


def single(first="Aqsa", last="", flag=True, **extra):
    return person(first=first, last=last, dob=date(1990, 1, 31), passport_single_name=flag, **extra)[0]


# ---------- saving ----------

def test_a_single_name_customer_is_saved_as_it_is(db):
    created = api().post("/v1/admin/customers", json={**CUSTOMER, "first_name": "Aqsa", "passport_single_name": True,
                                                       "father_husband_name": " Ahmed ", "other_names": "Aqsa Bibi", "name_note": ""})
    assert created.status_code == 201, created.text
    saved = created.json()["person"]
    assert saved["first_name"] == "Aqsa" and saved.get("last_name", "") == "" and saved["passport_single_name"] is True
    assert saved["father_husband_name"] == "Ahmed" and saved["other_names"] == "Aqsa Bibi" and "name_note" not in saved
    assert "FNU" not in str(saved) and "LNU" not in str(saved)


def test_the_one_name_may_be_the_last_name(db):
    created = api().post("/v1/admin/customers", json={**CUSTOMER, "last_name": "Aqsa", "passport_single_name": True})
    assert created.status_code == 201, created.text


def test_name_rules_for_the_form(db):
    client = api()
    both = client.post("/v1/admin/customers", json={**CUSTOMER, "first_name": "Aqsa", "last_name": "Bibi", "passport_single_name": True})
    assert both.status_code == 422
    none = client.post("/v1/admin/customers", json={**CUSTOMER, "passport_single_name": True})
    assert none.status_code == 422
    # Without the checkbox both names stay required, as before.
    assert client.post("/v1/admin/customers", json={**CUSTOMER, "first_name": "Aqsa"}).status_code == 422
    assert client.post("/v1/admin/customers", json={**CUSTOMER, "first_name": "Aqsa", "last_name": "Bibi"}).status_code == 201


def test_edit_ticks_and_unticks_the_checkbox(db):
    client = api()
    saved = client.post("/v1/admin/customers", json={**CUSTOMER, "first_name": "Aqsa", "last_name": "Bibi"}).json()["person"]
    assert saved["passport_single_name"] is False
    ticked = client.patch(f"/v1/admin/customers/{saved['id']}", json={"passport_single_name": True, "last_name": ""})
    assert ticked.status_code == 200 and ticked.json()["passport_single_name"] is True
    assert client.patch(f"/v1/admin/customers/{saved['id']}", json={"passport_single_name": False}).status_code == 422  # one name left
    back = client.patch(f"/v1/admin/customers/{saved['id']}", json={"passport_single_name": False, "last_name": "Bibi"})
    assert back.status_code == 200 and back.json()["passport_single_name"] is False


# ---------- the rules ----------

def test_only_etihad_and_qatar_are_seeded(db):
    rules = {r["airline_code"]: r for r in rules_api().get("/v1/admin/airline-ticket-name-rules").json()["rules"]}
    assert set(rules) == {"EY", "QR"} and all(r["source"] == "Zaibi41/travelian#333" and r["filler"] == "FNU" for r in rules.values())


def test_rules_are_added_changed_and_deleted_with_source_and_date(db):
    client = rules_api()
    body = {"airline_name": "Example Air", "filler": "LNU", "source": "Airline desk, written reply", "checked_on": "2026-12-01"}
    assert client.put("/v1/admin/airline-ticket-name-rules/xx", json=body).json()["airline_code"] == "XX"
    assert client.put("/v1/admin/airline-ticket-name-rules/XX", json={**body, "filler": "FNU"}).json()["filler"] == "FNU"
    assert client.put("/v1/admin/airline-ticket-name-rules/XX", json={**body, "checked_on": "2999-01-01"}).status_code == 422
    assert client.delete("/v1/admin/airline-ticket-name-rules/XX").status_code == 204
    assert client.delete("/v1/admin/airline-ticket-name-rules/XX").status_code == 404
    assert rules_api(STAFF).put("/v1/admin/airline-ticket-name-rules/XX", json=body).status_code == 403
    assert rules_api(STAFF).get("/v1/admin/airline-ticket-name-rules").json()["can_edit"] is False


# ---------- ticket names ----------

def test_etihad_and_qatar_write_the_name_with_fnu(db):
    for code in ("EY", "QR"):
        [result] = ticket_names.for_passengers([(0, "Aqsa", "MISS")], [code])
        assert (result.status, result.first_name, result.last_name, result.ticket_name) == ("ok", "FNU", "AQSA", "AQSA/FNU MISS")


def test_no_rule_and_different_rules_stop(db):
    [none] = ticket_names.for_passengers([(0, "Aqsa", "MR")], ["PK"])
    assert none.status == "no_rule" and "PK" in none.message and none.ticket_name is None
    [mixed] = ticket_names.for_passengers([(0, "Aqsa", "MR")], ["EY", "PK"])  # one airline without a rule stops the booking
    assert mixed.status == "no_rule"
    ticket_name_rules.save_rule(None, "PK", "Example", "LNU", "Airline desk", date(2026, 12, 1))
    [differs] = ticket_names.for_passengers([(0, "Aqsa", "MR")], ["EY", "PK"])
    assert differs.status == "differs"
    [same] = ticket_names.for_passengers([(0, "Aqsa", "MR")], ["EY", "QR"])
    assert same.status == "ok"


def hold_request(*passengers, confirmed=False):
    return HoldRequest.model_validate({
        "quote_id": "q" * 12, "confirmed_total": {"amount_minor": 1, "currency": "PKR"}, "contact": {"first_name": "Cu", "last_name": "Stomer", "phone_code": "92", "phone": "3001234567", "email": "a@b.invalid"},
        "passengers": list(passengers), "ticket_names_confirmed": confirmed})


def test_the_hold_derives_the_ticket_name_and_needs_confirmation(db):
    saved = single(document=passport())
    both = person(first="Both", last="Names", dob=date(1985, 5, 5), document=passport("CD7654321"))[0]
    request = hold_request({"type": "ADT", "traveler_id": saved.id}, {"type": "ADT", "traveler_id": both.id})
    resolved, _links = flight_holds.resolve_saved(request, None)
    assert [p.single_name for p in resolved.passengers] == ["first_name", None]
    with pytest.raises(flight_holds.HoldError) as stop:
        flight_holds.apply_ticket_names(resolved, quote(ref("EY")))
    assert stop.value.code == "ticket_names_not_confirmed" and "AQSA/FNU" in stop.value.message
    done = flight_holds.apply_ticket_names(resolved.model_copy(update={"ticket_names_confirmed": True}), quote(ref("EY"), ref("QR", "AUH", "DOH")))
    assert (done.passengers[0].first_name, done.passengers[0].last_name) == ("FNU", "AQSA")
    assert (done.passengers[1].first_name, done.passengers[1].last_name) == ("Both", "Names")  # both names: unaffected
    assert saved_names(saved.id) == ("Aqsa", "")  # the saved person keeps the passport name


def saved_names(person_id):
    from app.db import agencies
    from sqlalchemy import text
    with agencies.application_engine().begin() as connection:
        return tuple(connection.execute(text("SELECT first_name, last_name FROM saved_people WHERE id = :i"), {"i": person_id}).one())


def test_the_hold_stops_without_a_rule(db):
    saved = single(first="", last="Aqsa", document=passport())
    resolved, _ = flight_holds.resolve_saved(hold_request({"type": "ADT", "traveler_id": saved.id}, confirmed=True), None)
    assert resolved.passengers[0].single_name == "last_name"
    with pytest.raises(flight_holds.HoldError) as stop:
        flight_holds.apply_ticket_names(resolved, quote(ref("EY"), ref("PK", "DXB", "LHR")))
    assert stop.value.status == 409 and stop.value.code == "ticket_name_rule_missing" and "PK" in stop.value.message


def test_typed_passengers_cannot_claim_a_single_name(db):
    typed = {"type": "ADT", "title": "MR", "first_name": "Aqsa", "last_name": "", "single_name": "first_name", "date_of_birth": "1990-01-31", "id_type": "NATI", "nationality": "PAK",
             "document_number": "3520212345671"}
    with pytest.raises(flight_holds.HoldError) as refused:
        flight_holds.resolve_saved(hold_request(typed), None)
    assert refused.value.code == "single_name_needs_saved_person"
    with pytest.raises(Exception):  # an empty name without the saved person's flag is still a missing name
        hold_request({**typed, "single_name": None})


def test_preview_shows_the_names_and_the_uae_warning(db, monkeypatch):
    saved = single(document=passport())
    both = person(first="Both", last="Names", dob=date(1985, 5, 5), document=passport("CD7654321"))[0]
    monkeypatch.setattr(live_flights, "get_quote", lambda quote_id, user: quote(ref("EY", "LHE", "AUH")))
    shown = rules_api().post("/v1/live-ticketing/flights/ticket-names", json={
        "quote_id": "q" * 12, "passengers": [{"position": 0, "traveler_id": saved.id, "title": "MISS"}, {"position": 1, "traveler_id": both.id}]}).json()
    assert shown["can_continue"] is True and [p["ticket_name"] for p in shown["passengers"]] == ["AQSA/FNU MISS"]
    assert shown["warnings"] == [ticket_names.UAE_WARNING]
    monkeypatch.setattr(live_flights, "get_quote", lambda quote_id, user: quote(ref("PK", "LHE", "LHR")))
    stopped = rules_api().post("/v1/live-ticketing/flights/ticket-names", json={
        "quote_id": "q" * 12, "passengers": [{"position": 0, "traveler_id": saved.id}]}).json()
    assert stopped["can_continue"] is False and stopped["passengers"][0]["status"] == "no_rule" and stopped["warnings"] == []
    nobody = rules_api().post("/v1/live-ticketing/flights/ticket-names", json={"quote_id": "q" * 12, "passengers": [{"position": 0, "traveler_id": both.id}]}).json()
    assert nobody == {"passengers": [], "warnings": [], "can_continue": True}
