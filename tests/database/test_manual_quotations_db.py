"""Manual quotations end to end (routes, store, renderers): prices worked out by the gateway, scope, accept without booking,
and nothing internal on anything the customer receives."""

import json
from datetime import date, datetime, timedelta
from unittest.mock import AsyncMock, patch

import pymupdf
import pytest
import sqlalchemy as sa
from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.api.routes import quotations as routes
from app.core.agency_user import AgencyViewer, require_booking_user
from app.core.field_visibility import NONE, BackOfficeUser
from app.db import quotations as store
from app.services import live_flights, public_booking, quotations as service
from tests.documents import quotation_pdf

GO = (date.today() + timedelta(days=40)).isoformat()
BACK_AGAIN = (date.today() + timedelta(days=54)).isoformat()
MID = (date.today() + timedelta(days=48)).isoformat()
STAFF = BackOfficeUser(user_id="u-staff-secret", role="staff", visibility=NONE)
NOOR = AgencyViewer(user_id="u-noor-secret", role="agency_owner", visibility=NONE, agency_id="ag-noor")
OTHER = AgencyViewer(user_id="u-other", role="agency_owner", visibility=NONE, agency_id="ag-other")

FLIGHT_ROW = {"origin": "lhe", "destination": "JED", "airline": "Saudia", "flight_number": "SV735", "date": GO, "departure_time": "22:30",
              "arrival_time": "01:45", "stops": 0, "baggage": "2x23 kg"}
UMRAH = {
    "product": "umrah", "customer_name": "Ayesha Khan", "markup_minor": 1_000_000,
    "prices": [{"kind": "sharing", "count": 2, "cost_minor": 20_011_100}, {"kind": "quad", "count": 0, "cost_minor": 22_000_000},
               {"kind": "triple", "count": 0, "cost_minor": 24_000_000}, {"kind": "double", "count": 1, "cost_minor": 28_000_000},
               {"kind": "child", "count": 1, "cost_minor": 15_000_000}, {"kind": "infant", "count": 1, "cost_minor": 4_000_000}],
    "umrah": {"name": "15-day Standard", "departure_date": GO, "return_date": BACK_AGAIN, "departure_city": "Lahore",
              "makkah": {"name": "Hotel Al Safwah", "check_in": GO, "check_out": MID, "distance_m": 450, "meals": "Breakfast"},
              "madinah": {"name": "Hotel Taiba", "check_in": MID, "check_out": BACK_AGAIN, "distance_m": 200, "meals": "Half board"},
              "inclusions": {"visa": True, "transport": True, "ziyarat": False, "ticket": False},
              "transport_note": "Private car, airport to hotel"},
    "notes": "Passport valid for 6 months.", "show_per_person": True, "show_validity": True}
FLIGHT = {"product": "flight", "trip_type": "oneway", "customer_name": "Bilal", "flights": [FLIGHT_ROW], "markup_percent": 10,
          "prices": [{"kind": "adult", "count": 2, "cost_minor": 10_000_000}, {"kind": "child", "count": 0, "cost_minor": 0},
                     {"kind": "infant", "count": 1, "cost_minor": 1_000_000}],
          "refund_note": "Non-refundable, date change Rs 5,000", "show_per_person": True, "show_validity": True}


@pytest.fixture
def api(database):
    connection, _, _ = database
    connection.execute(sa.text("INSERT INTO agencies (id, name, contact_phone) VALUES ('ag-noor', 'Al Noor', '+923001234567'), ('ag-other', 'Other Co', NULL)"))
    app = FastAPI()
    app.include_router(routes.router, prefix="/v1")
    app.include_router(routes.public_router, prefix="/v1")
    state = {"viewer": NOOR}
    app.dependency_overrides[require_booking_user] = lambda: state["viewer"]
    with patch.object(routes, "PUBLIC_LIMIT", public_booking.RateLimiter(100, 60)):
        client = TestClient(app)
        client.state, client.connection = state, connection
        yield client


def create(api, body=UMRAH, **extra):
    answer = api.post("/v1/quotations/manual", json={**body, **extra})
    assert answer.status_code == 201, answer.text
    return answer.json()


def words(pdf: bytes) -> str:
    with pymupdf.open(stream=pdf, filetype="pdf") as document:
        return " ".join(" ".join(page.get_text() for page in document).split())


def count(api) -> int:
    return api.connection.scalar(sa.text("SELECT count(*) FROM quotations"))


def test_the_gateway_works_out_every_price_and_the_total(api):
    made = create(api)
    assert (made["source"], made["product"], made["status"]) == ("manual", "umrah", "draft") and made["id"] == made["id"].lower()
    # Rs 10,000 markup over sharing 2 + double 1 + child 1 = 4 people, none on the infant
    prices = {line["kind"]: (line["label"], line["count"], line["price"]["amount_minor"]) for line in made["price_lines"]}
    assert prices == {"sharing": ("Sharing", 2, 20_261_100), "quad": ("Quad", 0, 22_250_000), "triple": ("Triple", 0, 24_250_000),
                      "double": ("Double", 1, 28_250_000), "child": ("Child", 1, 15_250_000), "infant": ("Infant", 1, 4_000_000)}
    total = 2 * 20_261_100 + 28_250_000 + 15_250_000 + 4_000_000
    assert made["total"]["amount_minor"] == total == made["fare"]["amount_minor"] + made["markup"]["amount_minor"]
    assert made["markup"]["amount_minor"] == 1_000_000
    assert made["travelers"] == {"adults": 3, "children": 1, "infants": 1}
    row = api.connection.execute(sa.text("SELECT search_request, price_lines, package FROM quotations WHERE id = :id"), {"id": made["id"]}).one()
    assert row.search_request == {"source": "manual", "markup_minor": 1_000_000, "show_per_person": True, "show_validity": True}
    assert set(row.price_lines[0]) == {"kind", "label", "count", "cost_minor", "price_minor"} and row.package["name"] == "15-day Standard"


def test_a_percentage_markup_goes_on_each_cost_and_a_flight_keeps_no_umrah_package(api):
    made = create(api, FLIGHT)
    assert [(line["kind"], line["price"]["amount_minor"]) for line in made["price_lines"]] == [("adult", 11_000_000), ("infant", 1_100_000)]
    assert made["total"]["amount_minor"] == 23_100_000 and made["product"] == "flight" and "package" not in made
    flight = made["flights"][0]
    assert flight["origin"] == "LHE" and flight["arrival_local"][:10] > flight["departure_local"][:10]  # lands the next day
    assert made["trip"]["origin"] == "LHE" and made["trip"]["destination"] == "JED" and made["trip"]["cabin"] == ""


def test_a_markup_that_does_not_divide_keeps_each_price_whole_paisa_and_the_total_their_sum(api):
    body = {**FLIGHT, "markup_percent": None, "markup_minor": 100, "prices": [{"kind": "adult", "count": 3, "cost_minor": 1_000}]}
    made = create(api, body)
    assert made["price_lines"][0]["price"]["amount_minor"] == 1_034 and made["total"]["amount_minor"] == 3_102
    assert made["markup"]["amount_minor"] == 102


def test_the_preview_saves_nothing_and_saving_refuses_another_total(api):
    preview = api.post("/v1/quotations/manual/preview", json=UMRAH).json()
    assert "QUOTATION" in preview["html"] and count(api) == 0
    refused = api.post("/v1/quotations/manual", json={**UMRAH, "expected_total_minor": preview["total"]["amount_minor"] + 1})
    assert refused.status_code == 409 and refused.json()["code"] == "price_changed" and count(api) == 0
    made = create(api, expected_total_minor=preview["total"]["amount_minor"], valid_until=preview["valid_until"])
    assert made["total"] == preview["total"] and datetime.fromisoformat(made["valid_until"]) == datetime.fromisoformat(preview["valid_until"])


def test_the_markup_starts_at_the_last_one_used_for_the_product_and_scope(api):
    create(api, FLIGHT)
    blank = {key: value for key, value in FLIGHT.items() if key != "markup_percent"}
    assert api.post("/v1/quotations/manual/preview", json=blank).json()["markup_percent"] == 10
    umrah = {key: value for key, value in UMRAH.items() if key != "markup_minor"}
    assert api.post("/v1/quotations/manual/preview", json=umrah).json()["markup"]["amount_minor"] == 0
    api.state["viewer"] = OTHER
    assert api.post("/v1/quotations/manual/preview", json=blank).json()["markup"]["amount_minor"] == 0


@pytest.mark.parametrize("change", [
    {"prices": [{"kind": "adult", "count": 1, "cost_minor": 100}]}, {"prices": [{"kind": "child", "count": 1, "cost_minor": 100}]},
    {"prices": [{"kind": "sharing", "count": 0, "cost_minor": 100}]}, {"prices": [{"kind": "sharing", "count": 1, "cost_minor": 100.5}]},
    {"prices": [{"kind": "sharing", "count": 1, "cost_minor": -1}]}, {"prices": [{"kind": "suite", "count": 1, "cost_minor": 100}]},
    {"prices": [{"kind": "sharing", "count": 1, "cost_minor": 100}, {"kind": "infant", "count": 2, "cost_minor": 100}]},
    {"umrah": None}, {"refund_note": "x"}, {"notes": "x" * 301}, {"total_minor": 1}, {"trip_type": "oneway"},
])
def test_a_wrong_umrah_price_or_field_is_refused_and_nothing_saved(api, change):
    assert api.post("/v1/quotations/manual", json={**UMRAH, **change}).status_code == 422 and count(api) == 0


@pytest.mark.parametrize("change", [
    {"flights": []}, {"flights": [FLIGHT_ROW] * 9}, {"trip_type": "roundtrip"}, {"trip_type": "multicity"}, {"trip_type": None},
    {"prices": [{"kind": "adult", "count": 10, "cost_minor": 100}]}, {"prices": [{"kind": "sharing", "count": 1, "cost_minor": 100}]},
    {"refund_note": "x" * 121}, {"valid_until": "2020-01-01T00:00:00Z"},
])
def test_a_wrong_flight_quote_is_refused(api, change):
    assert api.post("/v1/quotations/manual", json={**FLIGHT, **change}).status_code == 422 and count(api) == 0


@pytest.mark.parametrize("body,shown,on_page", [
    (UMRAH, ["Quotation for Ayesha Khan", "15-day Standard", "Departure from Lahore", "Makkah: Hotel Al Safwah", "Check-in", "Check-out", "8 nights · 450 m to the Haram",
             "Meals: Breakfast", "Madinah: Hotel Taiba", "6 nights · 200 m to Masjid an-Nabawi", "✓ Visa", "✓ Transport", "Ticket not included",
             "Private car, airport to hotel", "Price per person", "Sharing: Rs 202,611 × 2", "Quad: Rs 222,500", "Triple: Rs 242,500",
             "Double: Rs 282,500 × 1", "Child: Rs 152,500 × 1", "Infant: Rs 40,000 × 1", "Total: Rs 880,222", "Passport valid for 6 months.", "Valid until"],
     ["QUOTATION", "Al Noor", "PREPARED FOR", "Ayesha Khan", "TRIP SUMMARY", "15-day Standard · from Lahore", "ACCOMMODATION", "Hotel Al Safwah",
      "8 nights", "450 m", "to the Haram", "Breakfast", "Hotel Taiba", "6 nights", "to Masjid an-Nabawi", "PACKAGE PRICE", "Adult · Sharing",
      "PKR 202,611", "Adult · Quad room", "PKR 222,500", "Child", "PKR 152,500", "Infant", "PKR 40,000", "Adult · Triple room", "PKR 242,500", "INCLUSIONS",
      "Visa", "Transport", "Ticket not included", "Private car, airport to hotel", "Total package price", "PKR 880,222", "Passport valid for 6 months.",
      "Valid until"]),
    (FLIGHT, ["Quotation for Bilal", "Saudia SV 735", "Baggage: 2x23 kg", "Adult: Rs 110,000 × 2", "Infant: Rs 11,000 × 1",
              "Total: Rs 231,000", "Non-refundable, date change Rs 5,000", "Valid until"],
     ["FLIGHT QUOTATION", "Al Noor", "PREPARED FOR", "Bilal", "SV 735", "Saudia", "Checked Bag: 2 × 23 KG", "AIR FARES", "PKR 110,000", "PKR 11,000",
      "Total price", "PKR 231,000", "Non-refundable, date change Rs 5,000", "Valid until"]),
])
def test_the_image_pdf_message_and_public_page_have_the_quote_and_nothing_internal(api, body, shown, on_page):
    made = create(api, body)
    quotation = store.get(made["id"])
    png = api.get(f"/v1/quotations/{made['id']}/image")
    assert png.content[:8] == b"\x89PNG\r\n\x1a\n" and int.from_bytes(png.content[16:20], "big") == 1654
    image = words(quotation_pdf(quotation, service.now()))  # the text the PNG is drawn from
    pdf = words(api.get(f"/v1/quotations/{made['id']}/pdf").content)
    share = api.get(f"/v1/quotations/{made['id']}/share").json()
    for text, parts in ((image, on_page), (pdf, on_page), (" ".join(share["image_text"].split()), shown)):
        for part in parts:
            assert part.lower() in text.lower(), part
        assert "Al Noor" in text
    assert "+923001234567" in image and "travelian" not in image.lower() and "travelian" not in pdf.lower()
    public = api.get(f"/v1/public/quotations/{made['share_token']}").json()
    assert public["total"] == made["total"] and public["price_lines"] == made["price_lines"]
    customer = "\n".join([image, pdf, share["image_text"], share["whatsapp_text"], json.dumps(public)]).lower()
    costs = [line["cost_minor"] for line in body["prices"] if line["count"]]
    for internal in ("cost", "markup", "supplier", "ag-noor", "u-noor-secret", made["id"]):
        assert internal not in customer, internal
    for cost in costs:
        if cost % 1_000_000:  # a cost unlike any selling price
            assert f"{cost // 100:,}" not in customer and str(cost) not in customer
    assert quotation_pdf(quotation, service.now())[:4] == b"%PDF"


def test_an_agency_sees_and_changes_only_its_own(api):
    made = create(api)
    assert made["can_change"] and made["manual"]["prices"][0]["cost_minor"] == 20_011_100
    api.state["viewer"] = OTHER
    assert api.get(f"/v1/quotations/{made['id']}").status_code == 404
    assert api.post(f"/v1/quotations/{made['id']}/accept", json={}).status_code == 404
    assert api.post(f"/v1/quotations/{made['id']}/revise", json={"manual": UMRAH}).status_code == 404
    assert api.get("/v1/quotations").json()["total"] == 0
    api.state["viewer"] = STAFF  # back office reads every quotation, changes only Travelian's own, and gets no input back
    seen = api.get(f"/v1/quotations/{made['id']}").json()
    assert not seen["can_change"] and "manual" not in seen
    assert api.post(f"/v1/quotations/{made['id']}/accept", json={}).status_code == 403


def test_revising_replaces_what_was_typed_and_adds_a_revision(api):
    made = create(api)
    api.post(f"/v1/quotations/{made['id']}/send")
    typed = {**made["manual"], "notes": "New note", "prices": [{"kind": "double", "count": 2, "cost_minor": 30_000_000}], "markup_minor": 200_000}
    revised = api.post(f"/v1/quotations/{made['id']}/revise", json={"manual": typed})
    assert revised.status_code == 200, revised.text
    revised = revised.json()
    assert (revised["revision"], revised["status"], revised["notes"]) == (2, "draft", "New note")
    assert revised["total"]["amount_minor"] == 60_200_000 and revised["valid_until"] == made["valid_until"]
    # only the markup: the same costs are priced again
    again = api.post(f"/v1/quotations/{made['id']}/revise", json={"markup_minor": 0}).json()
    assert again["total"]["amount_minor"] == 60_000_000 and again["revision"] == 3 and again["notes"] == "New note"
    assert api.post(f"/v1/quotations/{made['id']}/revise", json={"refresh_price": True}).status_code == 422
    other = api.post(f"/v1/quotations/{made['id']}/revise", json={"manual": FLIGHT})
    assert other.status_code == 422 and other.json()["code"] == "product_changed"


def test_a_flight_quote_reads_back_as_it_was_typed(api):
    made = create(api, FLIGHT)
    typed = made["manual"]
    assert typed["trip_type"] == "oneway" and typed["markup_percent"] == 10 and typed["flights"][0]["arrival_time"] == "01:45"
    assert api.post(f"/v1/quotations/{made['id']}/revise", json={"manual": typed}).json()["total"] == made["total"]


def test_accepting_only_marks_it_accepted_and_never_searches_holds_or_books(api):
    made = create(api)
    bookings = api.connection.scalar(sa.text("SELECT count(*) FROM bookings"))
    with patch.object(live_flights, "search", new=AsyncMock(side_effect=AssertionError)) as search, \
         patch.object(live_flights, "reprice", new=AsyncMock(side_effect=AssertionError)) as reprice:
        answer = api.post(f"/v1/quotations/{made['id']}/accept", json={})
    assert answer.status_code == 200, answer.text
    assert "revalidation" not in answer.json() and answer.json()["quotation"]["status"] == "accepted"
    search.assert_not_called(), reprice.assert_not_called()
    assert api.connection.scalar(sa.text("SELECT count(*) FROM bookings")) == bookings
    assert store.get(made["id"]).booking_id is None
    assert api.post(f"/v1/quotations/{made['id']}/accept", json={}).json()["code"] == "already_accepted"
    assert api.post(f"/v1/quotations/{made['id']}/revise", json={"manual": UMRAH}).status_code == 409
    linked = api.post(f"/v1/quotations/{made['id']}/booking", json={"booking_id": "TRV-ABC123"})
    assert linked.status_code == 422 and linked.json()["code"] == "manual_quote"


def test_a_manual_quote_does_not_set_the_search_previews_markup(api):
    create(api, FLIGHT)
    assert store.latest_markup("ag-noor") is None


VISA = {"kind": "visa", "country": "Saudi Arabia", "visa_type": "Umrah visa", "entries": "Single entry", "processing_time": "5 days",
        "passengers": 3, "fee_minor": 2_500_000}
CAR = {"kind": "service", "name": "Private transport", "quantity": 2, "rate_minor": 1_000_000}


@pytest.mark.parametrize("body", [UMRAH, FLIGHT])
def test_visa_and_service_lines_are_priced_by_the_gateway_and_counted_in_the_total(api, body):
    plain = create(api, body)["total"]["amount_minor"]
    made = create(api, body, extra_lines=[VISA, CAR])
    assert [line["amount"]["amount_minor"] for line in made["extra_lines"]] == [7_500_000, 2_000_000]
    assert made["total"]["amount_minor"] == made["subtotal"]["amount_minor"] == plain + 9_500_000
    assert store.get(made["id"]).extra_lines == [VISA, CAR]
    text = " ".join(words(api.get(f"/v1/quotations/{made['id']}/pdf").content).split())
    for part in ("VISA SERVICES", "Saudi Arabia", "Umrah visa", "Single entry", "5 days", "3 PKR 25,000 PKR 75,000",
                 "Private transport 2 PKR 10,000 PKR 20,000"):
        assert part in text, part


HOTEL = {"kind": "hotel", "hotel": "Synthetic Hotel", "city": "Dubai", "check_in": "2027-03-12", "check_out": "2027-03-16", "rooms": 2,
         "rate_minor": 1_000_000}


def test_a_priced_hotel_stay_is_rooms_times_nights_times_rate_and_prints_as_accommodation(api):
    plain = create(api, FLIGHT)["total"]["amount_minor"]
    made = create(api, FLIGHT, extra_lines=[HOTEL])
    line = made["extra_lines"][0]
    assert (line["nights"], line["amount"]["amount_minor"]) == (4, 8_000_000)
    assert made["total"]["amount_minor"] == plain + 8_000_000
    assert store.get(made["id"]).extra_lines == [HOTEL]
    text = " ".join(words(api.get(f"/v1/quotations/{made['id']}/pdf").content).split())
    assert "ACCOMMODATION" in text and "Synthetic Hotel" in text and "PKR 80,000" in text and "4 nights" in text


@pytest.mark.parametrize("line", [{**HOTEL, "check_out": "2027-03-12"}, {**HOTEL, "rooms": 0}, {**VISA, "passengers": 0}, {**VISA, "fee_minor": -1}, {**CAR, "quantity": 0}, {**CAR, "amount": 1},
                                  {"kind": "hotel", "name": "x", "quantity": 1, "rate_minor": 1}])
def test_a_wrong_extra_line_is_refused(api, line):
    assert api.post("/v1/quotations/manual", json={**UMRAH, "extra_lines": [line]}).status_code == 422 and count(api) == 0


def test_nights_are_worked_out_from_check_in_and_check_out(api):
    made = create(api)
    assert (made["package"]["makkah"]["nights"], made["package"]["madinah"]["nights"]) == (8, 6)
    assert "nights" not in made["manual"]["umrah"]["makkah"]
    stay = " – ".join(f"{day.day} {day:%b %Y}" for day in (date.fromisoformat(GO), date.fromisoformat(MID)))  # the dates move with today
    assert stay in " ".join(words(api.get(f"/v1/quotations/{made['id']}/pdf").content).split())
    for change in ({"check_out": GO}, {"nights": 3}):
        package = {**UMRAH["umrah"], "makkah": {**UMRAH["umrah"]["makkah"], **change}}
        assert api.post("/v1/quotations/manual", json={**UMRAH, "umrah": package}).status_code == 422


def test_a_discount_shows_subtotal_discount_and_total_and_cannot_exceed_the_subtotal(api):
    subtotal = create(api)["subtotal"]["amount_minor"]
    for path in ("/v1/quotations/manual", "/v1/quotations/manual/preview"):
        refused = api.post(path, json={**UMRAH, "discount_minor": subtotal + 1})
        assert refused.status_code == 422 and refused.json()["code"] == "discount_too_large"
    made = create(api, discount_minor=1_000_000)
    assert made["total"]["amount_minor"] == subtotal - 1_000_000 and made["discount"]["amount_minor"] == 1_000_000
    text = " ".join(words(api.get(f"/v1/quotations/{made['id']}/pdf").content).split())
    assert "Subtotal PKR 880,222" in text and "Discount – PKR 10,000" in text and "Total package price PKR 870,222" in text
    assert create(api, discount_minor=subtotal)["total"]["amount_minor"] == 0


@pytest.mark.parametrize("show", [True, False])
def test_the_customers_phone_and_email_print_only_when_ticked(api, show):
    made = create(api, customer_phone="+923007654321", customer_email="ayesha@example.com", show_contact=show)
    public = api.get(f"/v1/public/quotations/{made['share_token']}").json()
    text = words(api.get(f"/v1/quotations/{made['id']}/pdf").content) + api.get(f"/v1/quotations/{made['id']}/share").json()["image_text"]
    for value in ("+923007654321", "ayesha@example.com"):
        assert (value in text) is show and (value in json.dumps(public)) is show
    assert made["customer_phone"] == "+923007654321"  # the sender always sees it
    assert api.post("/v1/quotations/manual", json={**UMRAH, "customer_email": "not-an-email"}).status_code == 422


def test_amount_received_gives_a_balance_and_posts_nothing(api):
    made = create(api)
    total = made["total"]["amount_minor"]
    url = f"/v1/quotations/{made['id']}/received"
    money_tables = ("journals", "journal_lines", "agency_wallet_entries", "booking_payments")
    before = [api.connection.scalar(sa.text(f"SELECT count(*) FROM {table}")) for table in money_tables]
    hidden = api.post(url, json={"received_minor": 5_000_000}).json()
    assert hidden["balance"]["amount_minor"] == total - 5_000_000 and hidden["revision"] == 1 and hidden["total"] == made["total"]
    assert "Balance due" not in words(api.get(f"/v1/quotations/{made['id']}/pdf").content)
    assert "balance" not in api.get(f"/v1/public/quotations/{made['share_token']}").json()
    api.post(f"/v1/quotations/{made['id']}/accept", json={})  # money often comes after the yes
    assert api.post(url, json={"received_minor": 5_000_000, "show_balance": True}).status_code == 200
    text = " ".join(words(api.get(f"/v1/quotations/{made['id']}/pdf").content).split())
    assert "Amount received PKR 50,000" in text and "Balance due PKR 830,222" in text
    assert api.post(url, json={"received_minor": total + 1}).json()["code"] == "received_too_large"
    assert [api.connection.scalar(sa.text(f"SELECT count(*) FROM {table}")) for table in money_tables] == before
    api.state["viewer"] = OTHER
    assert api.post(url, json={"received_minor": 0}).status_code == 404
    api.state["viewer"] = STAFF
    assert api.post(url, json={"received_minor": 0}).status_code == 403


def test_a_revision_cannot_take_the_total_below_the_amount_received(api):
    made = create(api)
    api.post(f"/v1/quotations/{made['id']}/received", json={"received_minor": made["total"]["amount_minor"]})
    refused = api.post(f"/v1/quotations/{made['id']}/revise", json={"manual": {**made["manual"], "discount_minor": 100}})
    assert refused.status_code == 422 and refused.json()["code"] == "received_too_large"


def test_quote_terms_are_per_agency_and_travelians_and_print_at_the_foot(api):
    assert api.put("/v1/quotations/terms", json={"quote_terms": "  Al Noor terms apply.  "}).json() == {"quote_terms": "Al Noor terms apply."}
    assert api.put("/v1/quotations/terms", json={"quote_terms": "x" * 301}).status_code == 422
    mine = create(api)
    text = words(api.get(f"/v1/quotations/{mine['id']}/pdf").content)
    assert text.index("Valid until") < text.index("Al Noor terms apply.")
    api.state["viewer"] = STAFF
    assert api.put("/v1/quotations/terms", json={"quote_terms": "Staff"}).status_code == 403
    api.state["viewer"] = BackOfficeUser(user_id="u-root", role="super_admin", visibility=NONE)
    assert api.get("/v1/quotations/terms").json() == {"quote_terms": None}
    api.put("/v1/quotations/terms", json={"quote_terms": "Travelian terms."})
    ours = create(api)
    text = words(api.get(f"/v1/quotations/{ours['id']}/pdf").content)
    assert "Travelian terms." in text and "Al Noor terms" not in text
    api.state["viewer"] = OTHER
    assert api.get("/v1/quotations/terms").json() == {"quote_terms": None}
    api.state["viewer"] = AgencyViewer(user_id="u-x", role="agency_staff", visibility=NONE, agency_id="ag-noor")
    assert api.put("/v1/quotations/terms", json={"quote_terms": "no"}).status_code == 403


def test_a_flight_number_is_upper_cased_while_validating_so_a_stored_one_stays_valid(api):
    body = {**FLIGHT, "flights": [{**FLIGHT_ROW, "flight_number": "sv 735"}]}
    made = create(api, body)
    assert made["flights"][0]["flight_number"] == "SV 735" and made["manual"]["flights"][0]["flight_number"] == "SV 735"
    for bad in ("ß" * 10, "x" * 11, "PK;1"):
        answer = api.post("/v1/quotations/manual", json={**FLIGHT, "flights": [{**FLIGHT_ROW, "flight_number": bad}]})
        assert answer.status_code == 422, bad
    late = {**FLIGHT, "flights": [{**FLIGHT_ROW, "date": "9999-12-31"}]}
    assert api.post("/v1/quotations/manual", json=late).status_code == 422


def test_a_stored_row_that_fails_validation_does_not_break_the_list(api):
    made = create(api)
    good = create(api, FLIGHT)
    api.connection.execute(sa.text("UPDATE quotations SET package = jsonb_set(package, '{name}', to_jsonb(repeat('x', 500))) WHERE id = :id"),
                           {"id": made["id"]})
    api.connection.execute(sa.text("UPDATE quotations SET itinerary = jsonb_set(itinerary, '{0,flight_number}', to_jsonb(repeat('S', 20)))"
                                   " WHERE id = :id"), {"id": good["id"]})
    listed = api.get("/v1/quotations")
    assert listed.status_code == 200 and listed.json()["total"] == 2
    assert all("manual" not in item for item in listed.json()["items"])
    assert api.get(f"/v1/quotations/{good['id']}").status_code == 200


def test_a_revised_markup_is_stored_as_priced_and_cannot_be_sent_twice(api):
    made = create(api)
    both = api.post(f"/v1/quotations/{made['id']}/revise", json={"manual": made["manual"], "markup_minor": 0})
    assert both.status_code == 422 and both.json()["code"] == "two_markups" and store.get(made["id"]).revision == 1
    # Rs 1 over four people rounds to 25 paisa each; 2 paisa rounds up to 1 each, so the stored markup is 4
    revised = api.post(f"/v1/quotations/{made['id']}/revise", json={"markup_minor": 2}).json()
    stored = store.get(made["id"])
    lines = sum(line["count"] * line["price_minor"] for line in stored.price_lines)
    assert stored.fare_minor + stored.markup_minor == lines == revised["total"]["amount_minor"]
    assert stored.markup_minor == 4 and revised["manual"]["markup_minor"] == 2
    # the amount received is checked against exactly what would be stored
    api.post(f"/v1/quotations/{made['id']}/received", json={"received_minor": lines})
    assert api.post(f"/v1/quotations/{made['id']}/revise", json={"markup_minor": 0}).json()["code"] == "received_too_large"


def test_what_was_not_added_is_not_on_the_quote(api):
    bare = {"product": "umrah", "prices": [{"kind": "double", "count": 2, "cost_minor": 10_000_000}],
            "umrah": {"name": "Economy Umrah", "makkah": {"name": "Hotel One"}, "madinah": {"name": "Hotel Two"},
                      "inclusions": {"visa": True, "transport": False, "ziyarat": False, "ticket": False}}}
    made = create(api, bare)
    share = api.get(f"/v1/quotations/{made['id']}/share").json()
    printed = words(api.get(f"/v1/quotations/{made['id']}/pdf").content)
    for text in (printed, share["image_text"]):
        assert "Hotel One" in text and ("Rs 200,000" in text or "PKR 200,000" in text)
        for absent in ("Quotation for", "Departure", "Departs", "Check-in", "Night", " m to ", "Meals", "per person", "Valid until", "None"):
            assert absent not in text, absent
    public = api.get(f"/v1/public/quotations/{made['share_token']}").json()
    assert public["show_per_person"] is False and public["show_validity"] is False
    assert api.get(f"/v1/quotations/{made['id']}/image").content[:8] == b"\x89PNG\r\n\x1a\n"
    half = {**bare, "umrah": {**bare["umrah"], "makkah": {"name": "Hotel One", "check_in": GO}}}
    assert api.post("/v1/quotations/manual", json=half).status_code == 422
