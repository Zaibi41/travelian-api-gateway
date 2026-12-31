"""Customers & Travelers (gateway#112): counts, list filters, bookings count, flags and notes. Synthetic people only."""

from datetime import date, timedelta

from sqlalchemy import text

from app.api.routes import saved_people as routes
from app.api.routes.saved_people import AgencyPeopleViewer
from app.core.field_visibility import MANAGE_PEOPLE, NONE
from app.db import saved_people as store
from tests.database.test_booking_people import ACTOR, save
from tests.database.test_saved_people import ADMIN, STAFF, api, db, passport, person  # noqa: F401 (db is a fixture)

BASE = "/v1/admin/customers"


def ids(response):
    assert response.status_code == 200, response.text
    return {p["id"] for p in response.json()["results"]}


def link(connection, reference, customer=None, travelers=()):
    booking_id = connection.scalar(text("SELECT id FROM bookings WHERE reference = :r"), {"r": reference})
    if customer:
        connection.execute(text("UPDATE booking_customers SET person_id = :p WHERE booking_id = :b"), {"p": customer, "b": booking_id})
    for position, person_id in enumerate(travelers):
        connection.execute(text("UPDATE booking_travelers SET person_id = :p WHERE booking_id = :b AND position = :i"),
                           {"p": person_id, "b": booking_id, "i": position})


def test_counts_cover_only_the_callers_own_live_people(db):
    today = date.today()
    person(first="Sara", last="Ali", nationality="PAK", document=passport("AA1111111", today + timedelta(days=60)))
    person(first="Omar", last="Zaid", nationality="PAK", document=passport("BB2222222", today - timedelta(days=1)))
    first, _ = person(first="Hina", last="Noor", dob=date(1991, 1, 1))  # no nationality
    second, _ = store.create(None, ACTOR, {"first_name": "hina", "last_name": "NOOR", "date_of_birth": date(1991, 1, 1)}, None,
                             "keep_separate", None)
    person("ag-1", first="Agency", last="Own")
    body = api().get(f"{BASE}/counts").json()
    assert body == {"total": 4, "new": 4, "possible_duplicates": 2, "documents_expiring": 1, "missing_details": 2, "flagged": 0}
    assert api().get(f"{BASE}/counts", params={"period": "last-year"}).json()["new"] == 0


def test_a_shared_phone_alone_or_a_keep_separate_choice_is_not_a_duplicate(db):
    contact = {"phone_code": "92", "phone": "3001234567"}
    one, _ = person(first="Ali", last="Raza", dob=None, **contact)
    store.create(None, ACTOR, {"first_name": "Other", "last_name": "Name", **contact}, None, "keep_separate", None)
    assert api().get(f"{BASE}/counts").json()["possible_duplicates"] == 0
    twin, _ = store.create(None, ACTOR, {"first_name": "Ali", "last_name": "Raza", **contact}, None, "keep_separate", None)
    assert api().get(f"{BASE}/counts").json()["possible_duplicates"] == 2
    connection, _ = db
    store._event(connection, twin.id, ACTOR, "duplicate_choice", {"choice": "keep_separate", "other_person_id": one.id})
    assert api().get(f"{BASE}/counts").json()["possible_duplicates"] == 0


def test_filters_bookings_count_and_customer_owner(db):
    connection, metadata = db
    today = date.today()
    payer, _ = person(first="Payer", last="Khan", nationality="PAK")
    flyer, _ = person(first="Flyer", last="Khan", dob=date(1992, 2, 2), nationality="ARE",
                      document=passport("CC3333333", today + timedelta(days=30)))
    idle, _ = person(first="Idle", last="Khan", dob=date(1993, 3, 3), document=passport("DD4444444", today + timedelta(days=900)))
    save(connection, metadata)
    reference = connection.scalar(text("SELECT reference FROM bookings"))
    link(connection, reference, customer=payer.id, travelers=[flyer.id])

    counts = {p["id"]: p["bookings_count"] for p in api().get(BASE).json()["results"]}
    assert counts == {payer.id: 1, flyer.id: 1, idle.id: 0}
    assert ids(api().get(BASE, params={"last_booking": "this-year"})) == {payer.id, flyer.id}
    assert ids(api().get(BASE, params={"document_validity": "expiring"})) == {flyer.id}
    assert ids(api().get(BASE, params={"document_validity": "valid", "q": "Khan"})) == {idle.id}
    assert ids(api().get(BASE, params={"nationality": "ARE"})) == {flyer.id}
    assert ids(api().get(BASE, params={"document_expiry_from": str(today + timedelta(days=100))})) == {idle.id}
    assert ids(api().get(BASE, params={"customer_id": payer.id})) == {flyer.id}
    assert ids(api(ADMIN).get(BASE, params={"customer_id": idle.id})) == set()


def test_flag_and_notes_are_stored_listed_and_logged_without_their_text(db):
    saved, _ = person()
    other, _ = person(first="Normal", last="Person", dob=date(1970, 1, 1))
    flagged = api().put(f"{BASE}/{saved.id}/flag", json={"reason": "  Unpaid balance  "})
    assert flagged.status_code == 200 and flagged.json()["flag"]["reason"] == "Unpaid balance"
    noted = api().post(f"{BASE}/{saved.id}/notes", json={"note": "Call before issuing"})
    assert noted.status_code == 201 and noted.json()[0]["note"] == "Call before issuing"
    row = next(p for p in api().get(BASE).json()["results"] if p["id"] == saved.id)
    assert row["latest_note"] == "Call before issuing" and row["notes_count"] == 1
    assert ids(api().get(BASE, params={"flag": "restricted"})) == {saved.id}
    assert ids(api().get(BASE, params={"flag": "normal"})) == {other.id}
    assert api().get(f"{BASE}/counts").json()["flagged"] == 1
    assert "flag" not in api().delete(f"{BASE}/{saved.id}/flag").json()
    assert api().delete(f"{BASE}/{saved.id}/flag").status_code == 404
    events = api().get(f"{BASE}/{saved.id}/events").json()
    assert [e["action"] for e in events][-3:] == ["flagged", "note_added", "flag_cleared"]
    assert "Unpaid" not in str(events) and "Call before" not in str(events)


def test_flags_and_notes_need_manage_people_and_stay_in_the_owners_scope(db):
    saved, _ = person()
    theirs, _ = person("ag-1", first="Agency", last="Own")
    assert api(STAFF).put(f"{BASE}/{saved.id}/flag", json={"reason": "Some reason"}).status_code == 403
    assert api(STAFF).post(f"{BASE}/{saved.id}/notes", json={"note": "x"}).status_code == 403
    assert api(STAFF).delete(f"{BASE}/{saved.id}/flag").status_code == 403
    assert api().put(f"{BASE}/{theirs.id}/flag", json={"reason": "Some reason"}).status_code == 404
    assert api().get(f"{BASE}/{theirs.id}/notes").status_code == 404
    assert api().put(f"{BASE}/{saved.id}/flag", json={"reason": "    "}).status_code == 422


def test_merge_keeps_the_restriction_and_notes(db):
    source, _ = person(first="Old", last="Record")
    target, _ = person(first="New", last="Record", dob=date(1980, 1, 1))
    store.set_flag(None, ACTOR, source.id, "Source reason")
    store.add_note(None, ACTOR, source.id, "Source note")
    store.merge(None, ACTOR, source.id, target.id, "Same person")
    kept, _ = store.get(None, target.id)
    assert kept.flag_reason == "Source reason" and kept.latest_note == "Source note"


def test_merge_of_two_flagged_people_keeps_the_kept_records_flag(db):
    source, _ = person(first="Old", last="Record")
    target, _ = person(first="New", last="Record", dob=date(1980, 1, 1))
    store.set_flag(None, ACTOR, source.id, "Source reason")
    store.set_flag(None, ACTOR, target.id, "Target reason")
    store.merge(None, ACTOR, source.id, target.id, "Same person")
    assert store.get(None, target.id)[0].flag_reason == "Target reason"


def test_people_keep_working_before_the_migration_runs(db):
    connection, _ = db
    saved, _ = person()
    connection.execute(text("DROP TABLE saved_person_flags, saved_person_notes"))
    assert ids(api().get(BASE)) == {saved.id}
    assert "flagged" not in api().get(f"{BASE}/counts").json()
    assert api().get(BASE, params={"flag": "normal"}).status_code == 503
    assert api().put(f"{BASE}/{saved.id}/flag", json={"reason": "Some reason"}).status_code == 503


def test_expiry_limit_matches_document_validity():
    from app.core import pii

    for today in (date(2026, 8, 31), date(2026, 12, 31), date(2027, 1, 15), date(2027, 6, 30)):
        limit = routes._expiry_limit(today)
        assert pii.document_validity(limit, today) == "valid"
        assert pii.document_validity(limit - timedelta(days=1), today) == "expiring"


def test_an_agency_never_gets_flags_or_notes(db):
    theirs, _ = person("ag-1", first="Agency", last="Own")
    agency = api(AgencyPeopleViewer(ACTOR, "agency_owner", NONE, frozenset({MANAGE_PEOPLE}), agency_id="ag-1"))
    assert agency.put(f"{BASE}/{theirs.id}/flag", json={"reason": "Some reason"}).status_code == 403
    assert agency.delete(f"{BASE}/{theirs.id}/flag").status_code == 403
    assert agency.post(f"{BASE}/{theirs.id}/notes", json={"note": "x"}).status_code == 403
    assert agency.get(f"{BASE}/{theirs.id}/notes").status_code == 403
    assert agency.get(BASE, params={"flag": "normal"}).status_code == 403
    for row in (agency.get(BASE).json()["results"][0], agency.get(f"{BASE}/{theirs.id}").json()):
        assert not {"flag", "latest_note", "notes_count"} & set(row)
    assert "flagged" not in agency.get(f"{BASE}/counts").json()
