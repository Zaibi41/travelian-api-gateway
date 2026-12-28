"""Customer page links (migration 0081): who may make one, that the token works for one booking only until it is turned off
or expires, and that the page and its document carry nothing private. Synthetic data only."""

import json
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal

import pymupdf
import pytest
from fastapi import FastAPI, HTTPException
from fastapi.testclient import TestClient
from sqlalchemy import text

from app.api.routes import customer_links as routes
from app.core.agency_user import AgencyViewer, require_booking_user, resolve_agency_viewer
from app.core.authentication import AuthenticatedUser
from app.core.field_visibility import ALL, NONE, BackOfficeUser
from app.core.modules import module_for_path
from app.db import hotel_bookings as hotel_store
from app.db.supplier_bookings import CustomerRecord
from app.services import customer_trip as service, public_booking
from tests.database.test_booking_people import ACTOR, CUSTOMER, save

STAFF = BackOfficeUser("u-staff", "super_admin", ALL, frozenset())
OWNER = AgencyViewer(user_id="u-one", role="agency_owner", visibility=NONE, actions=frozenset(), agency_id="ag-1")
OTHER = AgencyViewer(user_id="u-two", role="agency_staff", visibility=NONE, actions=frozenset(), agency_id="ag-2")
TRIP = date.today() + timedelta(days=40)


def segment(day=TRIP, **more):
    return {"direction": "outbound", "origin": "KHI", "destination": "DXB", "airline_code": "PK", "airline_name": "PIA",
            "flight_number": "PK211", "departure_local": f"{day}T08:30", "arrival_local": f"{day}T10:45", "duration_minutes": 135,
            "stops": 0, "cabin": "economy", "baggage": "20 kg", "meal": "1",
            # none of this may reach the customer
            "supplier": "AIRSIALAPI", "provider": "southair", "supplier_cost": 45770, "airline_id": "AIRLINE-ID-77", **more}


@pytest.fixture
def db(database, monkeypatch):
    connection, metadata, _ = database
    for user in ("u-staff", "u-one", "u-two"):
        connection.execute(metadata.tables["users"].insert().values(id=user, cognito_issuer="https://t.invalid", cognito_sub=user))
    connection.execute(text("INSERT INTO agencies (id, name, status, contact_phone, contact_email, website) VALUES"
                            " ('ag-1', 'Synthetic One', 'active', '+923000000001', 'one@example.invalid', 'https://one.invalid'),"
                            " ('ag-2', 'Synthetic Two', 'active', NULL, NULL, NULL)"))
    for agency, user in (("ag-1", "u-one"), ("ag-2", "u-two")):
        connection.execute(text("INSERT INTO agency_cognito_assignments (agency_id, issuer, subject, user_id)"
                                " VALUES (:a, 'https://t.invalid', :u, :u)"), {"a": agency, "u": user})
    monkeypatch.setattr(routes, "VIEW_LIMIT", public_booking.RateLimiter(1000, 60))
    monkeypatch.setattr(routes, "DOCUMENT_LIMIT", public_booking.RateLimiter(1000, 60))
    return connection, metadata


def booking(db, agency="ag-1", legs=None, **columns):
    connection, metadata = db
    reference = save(connection, metadata, supplier_ref="SUPREF-991", supplier_response={"secret": "SUPPLIER-RAW"})
    values = {"agency_id": agency, "itinerary": json.dumps([segment()] if legs is None else legs), **columns}
    sets = ", ".join(f"{name} = CAST(:{name} AS jsonb)" if name in ("itinerary", "supplier_response") else f"{name} = :{name}" for name in values)
    connection.execute(text(f"UPDATE bookings SET {sets} WHERE reference = :r"), {**values, "r": reference})
    return reference


def api(viewer=None):
    app = FastAPI()
    app.include_router(routes.router, prefix="/v1")
    app.include_router(routes.public_router, prefix="/v1")
    if viewer is not None:
        app.dependency_overrides[require_booking_user] = lambda: viewer
    return TestClient(app)


def link(reference, viewer=OWNER) -> str:
    made = api(viewer).post(f"/v1/customer-links/{reference}")
    assert made.status_code == 201, made.text
    return made.json()["url"].split("#", 1)[1]


def page(token):
    return api().post("/v1/public/trip", json={"token": token})


def pdf_text(content: bytes) -> str:
    with pymupdf.open(stream=content, filetype="pdf") as document:
        return "\n".join(sheet.get_text() for sheet in document) + json.dumps(document.metadata)


#: What no customer link may show: passport number, date of birth, the customer's contact, supplier and provider, supplier
#: reference, cost, selling amounts and airline ids.
PRIVATE = ("AB1234567", "4567", "1990", "31 Jan", "3001234567", "ops@example.invalid", "SUPREF", "SUPPLIER-RAW", "southair",
           "Southair", "AIRSIAL", "45770", "457.70", "46700", "467", "AIRLINE-ID", "Passport")


def test_the_token_is_long_random_and_only_its_hash_is_kept(db):
    connection, _ = db
    reference = booking(db)
    made = api(OWNER).post(f"/v1/customer-links/{reference}").json()
    address, token = made["url"].split("#")
    assert address.endswith("/trip") and len(token) >= 43  # 256 bits, after '#': never sent to a web server
    stored = connection.execute(text("SELECT * FROM booking_customer_links")).mappings().all()
    assert [row["token_hash"] for row in stored] == [service.token_hash(token)]
    assert token not in str(stored)
    assert link(reference) != token


def test_one_token_opens_one_booking_and_shows_nothing_private(db):
    first, second = booking(db), booking(db)
    response = page(link(first))
    assert response.status_code == 200
    body = response.json()
    assert set(body) == {"brand", "reference", "pnr", "status", "flights", "passengers", "document"}
    assert body["reference"] == first and second not in response.text
    assert body["pnr"] == "63B55C" and body["document"] == "itinerary" and body["status"] == "On hold"
    assert body["brand"] == {"agency": True, "name": "Synthetic One", "phone": "+923000000001", "email": "one@example.invalid",
                             "website": "https://one.invalid"}
    assert [p["name"] for p in body["passengers"]] == ["Mr Sample Passenger", "Miss Baby Passenger"]
    assert set(body["passengers"][0]) == {"name", "type"}
    assert body["flights"][0]["flight_number"] == "PK 211"
    without_brand = json.dumps({k: v for k, v in body.items() if k not in ("brand", "reference", "flights")}) + json.dumps(body["flights"])
    assert not [word for word in PRIVATE if word in without_brand]
    assert response.headers["cache-control"] == "private, no-store"
    assert response.headers["referrer-policy"] == "no-referrer"
    assert response.headers["x-robots-tag"] == "noindex"


def test_the_document_has_no_passport_contact_fare_or_supplier(db):
    reference = booking(db)
    token = link(reference)
    response = api().post("/v1/public/trip/document", json={"token": token})
    assert response.status_code == 200 and response.headers["content-type"] == "application/pdf"
    assert response.headers["referrer-policy"] == "no-referrer" and "no-store" in response.headers["cache-control"]
    words = pdf_text(response.content).replace(reference, "")
    assert "Synthetic One" in words and "Sample Passenger" in words and "Travelian" not in words and "Traveli" not in words
    assert not [word for word in PRIVATE if word in words]
    assert "Total" not in words and "Paid" not in words
    image = api().post("/v1/public/trip/document", json={"token": token, "format": "png"})
    assert image.status_code == 200 and image.content.startswith(b"\x89PNG")


def test_travelians_own_booking_carries_travelians_brand(db):
    reference = booking(db, agency=None)
    brand = page(link(reference, STAFF)).json()["brand"]
    assert brand["agency"] is False and brand["name"] == "Travelian" and "logo" not in brand


def test_an_issued_booking_offers_the_eticket_with_ticket_numbers(db):
    connection, _ = db
    reference = booking(db, booking_status="ticket_issued", payment_status="paid", issuance_status="issued")
    connection.execute(text("UPDATE booking_travelers SET ticket_number = '214-' || position WHERE booking_id ="
                            " (SELECT id FROM bookings WHERE reference = :r)"), {"r": reference})
    token = link(reference)
    body = page(token).json()
    assert body["status"] == "Ticketed" and body["document"] == "eticket"
    assert [p["ticket_number"] for p in body["passengers"]] == ["214-0", "214-1"]
    response = api().post("/v1/public/trip/document", json={"token": token})
    assert "214-0" in pdf_text(response.content) and "eticket.pdf" in response.headers["content-disposition"]


def test_a_group_bookings_supplier_pnr_is_never_shown_even_to_a_staff_made_link(db):
    connection, _ = db
    reference = booking(db)
    connection.execute(text("UPDATE bookings SET product = 'group', pnr = 'GRPPNR' WHERE reference = :r"), {"r": reference})
    token = link(reference, STAFF)
    body = page(token).json()
    assert "pnr" not in body and "document" not in body and "GRPPNR" not in json.dumps(body)
    refused = api().post("/v1/public/trip/document", json={"token": token})
    assert refused.status_code == 404 and refused.json() == {"detail": "This page is not available."}
    connection.execute(text("UPDATE bookings SET booking_status = 'ticket_issued', issuance_status = 'issued', payment_status = 'paid',"
                            " supplier_response = CAST(:s AS jsonb) WHERE reference = :r"),
                       {"r": reference, "s": json.dumps({"final_pnr": "FINAL1"})})
    body = page(token).json()
    assert body["pnr"] == "FINAL1" and body["document"] == "eticket" and "GRPPNR" not in json.dumps(body)
    words = pdf_text(api().post("/v1/public/trip/document", json={"token": token}).content)
    assert "FINAL1" in words and "GRPPNR" not in words


def test_a_hotel_booking_shows_the_stay_without_a_supplier_voucher(db):
    reference = hotel_store.create(
        status="requested", currency="PKR", total_minor=2_688_000, cost_minor=2_000_000, actor_user_id="u-one", channel="staff",
        customer=CustomerRecord("Test", "Customer", "92", "3001234567", "ops@example.invalid"), book_hash="h", hold_expires_at=None,
        audit_details={}, provider="hotelbeds",
        stay=hotel_store.Stay(hotel_name="Hotel A", address="1 Road", city="Dubai", country_code="AE", star_rating=4, check_in=TRIP,
                              check_out=TRIP + timedelta(days=2), nights=2, room_name="Twin", board="Breakfast", cancellation="non_refundable",
                              free_cancellation_until=None, rooms=[{"adults": 1, "children_ages": [], "guests": [{"first_name": "A", "last_name": "Guest"}]}],
                              supplier_amount=Decimal("123.45"), supplier_currency="EUR", exchange_rate=Decimal("300")))
    token = link(reference)
    response = page(token)
    body = response.json()
    assert body["hotel"]["name"] == "Hotel A" and body["status"] == "Request received" and "document" not in body
    assert not [w for w in ("hotelbeds", "123.45", "EUR", "2688", "2000000", "3001234567", "ops@") if w in response.text]
    assert api().post("/v1/public/trip/document", json={"token": token}).status_code == 404


def test_unknown_expired_turned_off_and_replaced_all_give_the_same_answer(db):
    connection, _ = db
    reference = booking(db)
    replaced = link(reference)
    expired = link(reference)
    assert page(expired).status_code == 200
    connection.execute(text("UPDATE booking_customer_links SET expires_at = now() - interval '1 second'"))
    answers = {name: page(token) for name, token in (("replaced", replaced), ("expired", expired), ("unknown", "x" * 43),
                                                     ("empty", ""), ("huge", "a" * 5000), ("odd", "é/../?#"))}
    turned_off = link(reference)
    assert api(OWNER).delete(f"/v1/customer-links/{reference}").json() == {"active": False}
    answers["off"] = page(turned_off)
    answers["document"] = api().post("/v1/public/trip/document", json={"token": turned_off})
    assert {(r.status_code, r.content, r.headers.get("cache-control"), r.headers.get("referrer-policy")) for r in answers.values()} == {
        (404, b'{"detail":"This page is not available."}', "private, no-store", "no-referrer")}


def test_it_expires_at_the_end_of_the_30th_day_after_the_last_travel_date(db):
    reference = booking(db, legs=[segment(), segment(TRIP + timedelta(days=7), direction="return", origin="DXB", destination="KHI")])
    made = api(OWNER).post(f"/v1/customer-links/{reference}").json()
    expires = datetime.fromisoformat(made["expires_at"].replace("Z", "+00:00"))
    last = TRIP + timedelta(days=7)
    assert expires == datetime(last.year, last.month, last.day, 19, tzinfo=timezone.utc) + timedelta(days=30)  # midnight PKT
    state = api(OWNER).get(f"/v1/customer-links/{reference}").json()
    assert state["active"] is True and "url" not in state
    token = made["url"].split("#")[1]
    assert service.booking_for_token(token, expires - timedelta(seconds=1)).booking_id == reference
    assert service.booking_for_token(token, expires) is None


def test_no_link_for_a_long_past_trip_or_one_without_dates(db):
    old = booking(db, legs=[segment(date.today() - timedelta(days=60))])
    bare = booking(db, legs=[])
    for reference, words in ((old, "ended more than 30 days ago"), (bare, "no travel dates")):
        refused = api(OWNER).post(f"/v1/customer-links/{reference}")
        assert refused.status_code == 409 and words in refused.json()["detail"]


def test_only_the_bookings_agency_and_staff_may_share_it(db):
    reference = booking(db)
    travelians = booking(db, agency=None)
    token = link(reference)
    for stranger, target in ((OTHER, reference), (OWNER, travelians), (OWNER, "TRV-NOPE")):
        client = api(stranger)
        for response in (client.get(f"/v1/customer-links/{target}"), client.post(f"/v1/customer-links/{target}"),
                         client.delete(f"/v1/customer-links/{target}")):
            assert response.status_code == 404 and response.json() == {"detail": "Booking not found."}
    assert page(token).status_code == 200  # a stranger turned nothing off
    assert api(STAFF).get(f"/v1/customer-links/{reference}").json()["active"] is True


def test_signed_out_and_customer_accounts_are_refused(db):
    reference = booking(db)
    client = api()
    for call in (client.get, client.post, client.delete):
        assert call(f"/v1/customer-links/{reference}").status_code in (401, 503)  # 503: no sign-in service in tests
    with pytest.raises(HTTPException) as refused:
        resolve_agency_viewer(AuthenticatedUser(subject="someone-new", issuer="https://t.invalid", client_id="test"))
    assert refused.value.status_code == 403
    assert module_for_path("/v1/customer-links/TRV-1") == "bookings" and module_for_path("/v1/public/trip") is None


def test_the_public_page_changes_nothing(db):
    connection, _ = db
    reference = booking(db)
    token = link(reference)
    tables = ("bookings", "booking_travelers", "booking_customers", "booking_events", "booking_customer_links", "booking_payments")
    snapshot = lambda: {t: sorted(map(str, connection.execute(text(f"SELECT * FROM {t}")).all())) for t in tables}  # noqa: E731
    before = snapshot()
    assert page(token).status_code == 200
    assert api().post("/v1/public/trip/document", json={"token": token}).status_code == 200
    assert snapshot() == before
    assert {(route.path, tuple(route.methods)) for route in routes.public_router.routes} == {
        ("/public/trip", ("POST",)), ("/public/trip/document", ("POST",))}


def test_the_public_routes_are_rate_limited(db, monkeypatch):
    monkeypatch.setattr(routes, "VIEW_LIMIT", public_booking.RateLimiter(2, 60))
    monkeypatch.setattr(routes, "DOCUMENT_LIMIT", public_booking.RateLimiter(1, 60))
    assert [page("x" * 43).status_code for _ in range(3)] == [404, 404, 429]  # guesses count too
    ask = lambda: api().post("/v1/public/trip/document", json={"token": "x" * 43}).status_code  # noqa: E731
    assert [ask(), ask()] == [404, 429]
