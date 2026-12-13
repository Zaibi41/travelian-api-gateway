"""Issue 316: Add Customer saves the ID card and the passport together, in one step (both, either or neither)."""

from datetime import date

from tests.database.test_saved_people import ACTOR, CNIC, api, cnic, db, passport, person  # noqa: F401 - fixture

CUSTOMER = {"title": "MR", "first_name": "Test", "last_name": "Customer", "date_of_birth": "1990-01-31", "nationality": "PAK"}
ID_CARD = {"id_type": "NATI", "document_country": "PAK", "document_number": "3520212345671"}
PASSPORT = {"id_type": "PSPT", "document_country": "PAK", "document_number": "AB1234567", "document_expiry": "2031-01-01"}


def test_both_documents_are_saved_on_one_customer(db):
    created = api().post("/v1/admin/customers", json={**CUSTOMER, "documents": [ID_CARD, PASSPORT]})
    assert created.status_code == 201, created.text
    documents = {d["id_type"]: d["document_number"] for d in created.json()["person"]["documents"]}
    assert documents == {"NATI": "3520212345671", "PSPT": "AB1234567"}


def test_either_or_neither(db):
    client = api()
    only_card = client.post("/v1/admin/customers", json={**CUSTOMER, "documents": [ID_CARD]})
    assert [d["id_type"] for d in only_card.json()["person"]["documents"]] == ["NATI"]
    neither = client.post("/v1/admin/customers", json={**CUSTOMER, "first_name": "Other", "date_of_birth": "1985-05-05", "documents": []})
    assert neither.status_code == 201 and neither.json()["person"].get("documents", []) == []


def test_two_of_one_type_or_both_fields_are_refused(db):
    client = api()
    assert client.post("/v1/admin/customers", json={**CUSTOMER, "documents": [PASSPORT, {**PASSPORT, "document_number": "AB7654321"}]}).status_code == 422
    assert client.post("/v1/admin/customers", json={**CUSTOMER, "document": PASSPORT, "documents": [ID_CARD]}).status_code == 422


def test_a_passport_held_by_someone_else_saves_nothing(db):
    person(first="Someone", last="Else", dob=date(1970, 2, 2), document=passport("AB1234567"))
    client = api()
    refused = client.post("/v1/admin/customers", json={**CUSTOMER, "documents": [ID_CARD, PASSPORT]})
    assert refused.status_code == 409 and refused.json()["code"] == "document_belongs_to_another_person"
    assert client.get("/v1/admin/customers", params={"q": CNIC}).json()["results"] == []  # the ID card wasn't saved either
