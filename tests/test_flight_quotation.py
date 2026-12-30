"""The flight quotation's own rules (travelian#558): baggage words, fare rows that add up, layovers, class, no status."""

from dataclasses import replace

import pytest

from app.documents import flight_quotation, quotation as quotation_document, render
from tests.test_quotations import NOW, quotation


@pytest.mark.parametrize("text, searched, said", [
    ("7+30 kg", True, [("Hand Bag: ", "7 KG"), ("Checked Bag: ", "30 KG")]),
    ("7 kg", True, [("Hand Bag: ", "7 KG"), ("Checked Bag: ", "Not included")]),
    ("20 kg", False, [("Checked Bag: ", "20 KG")]),
    ("7+23+23 kg", True, [("Hand Bag: ", "7 KG"), ("Checked Bag: ", "23 KG / 23 KG")]),
    ("2×23 kg", False, [("Checked Bag: ", "2 × 23 KG")]),
])
def test_hand_and_checked_bags_are_said_separately(text, searched, said):
    assert flight_quotation._baggage(text, searched).pairs == said


@pytest.mark.parametrize("text", [None, "", "Baggage: check with airline", "Subject to supplier rules", "null"])
def test_unknown_baggage_is_said_in_words(text):
    assert flight_quotation._baggage(text, False).main == "Baggage info not available"


@pytest.mark.parametrize("markup", [0, 1_000_000, 1_000_001])
def test_each_type_has_a_row_and_the_rows_add_up_to_the_price(markup):
    saved = quotation(markup_minor=markup, fare_minor=26_000_000)
    prices = [{"type": "ADT", "count": 2, "each_minor": 10_000_000}, {"type": "CHD", "count": 1, "each_minor": 5_000_000},
              {"type": "INF", "count": 1, "each_minor": 1_000_000}]
    saved = replace(saved, search_request={**saved.search_request, "adults": 2, "children": 1, "infants": 1, "passenger_prices": prices})
    rows = flight_quotation.fare_rows(saved)
    assert [(label, count) for label, count, _ in rows] == [("Adult", 2), ("Child", 1), ("Infant", 1)]
    assert sum(amount for _, _, amount in rows) == 26_000_000 + markup
    assert rows[2][2] == 1_000_000  # an infant's fare carries no markup


def test_a_connection_is_a_row_per_flight_with_the_layover_between_and_no_status():
    parts = [{"origin": "LHE", "destination": "DXB", "departure_local": "2027-01-05T08:00", "arrival_local": "2027-01-05T10:00",
              "flight_number": "PK 1"},
             {"origin": "SHJ", "destination": "JED", "departure_local": "2027-01-05T13:00", "arrival_local": "2027-01-05T15:00",
              "flight_number": "PK 2"}]
    saved = quotation()
    stored = {**saved.itinerary[0], "origin": "LHE", "destination": "JED", "segments": parts, "stops": 1, "status": "Confirmed"}
    saved = replace(saved, itinerary=[stored], search_request={**saved.search_request, "cabin": "business"})
    made = quotation_document.document(saved, NOW)
    flights = made.sections[0]
    assert len(flights.rows) == 2 and flights.banners == {1: "Change airport: DXB to SHJ · 3h 00m"}
    assert flights.heading.endswith("1 stop") and "Business" in flights.rows[0][0].sub
    page = render.html(made)
    assert "Confirmed" not in page and "Trip summary" not in page and "FLIGHT QUOTATION" in page


def test_a_connection_on_another_airline_never_borrows_the_first_airlines_name():
    stored = {"airline_code": "PK", "airline_name": "PIA", "segments": [{"airline_code": "PK"}, {"airline_code": "QR"}]}
    assert [flight["airline_name"] for flight in flight_quotation._flights_of(stored)] == ["PIA", None]


def test_the_header_names_nobody_and_the_footer_says_who_made_it():
    """travelian#569."""
    saved = replace(quotation(), prepared_by="Ali Raza", customer_name="Ayesha")
    made = quotation_document.document(saved, NOW)
    assert made.signature == "Ali Raza · Travelian Private Limited" and made.prepared_label == "TO"
    assert not any(label == "Prepared by" for line in made.meta for label, _ in line)
    agency = quotation_document.document(replace(saved, agency_id="a-1", agency_name="Sky Travels"), NOW)
    assert agency.signature == "Ali Raza · Sky Travels" and "Travelian" not in render.html(agency).split("</style>")[1]
    nobody = quotation_document.document(replace(saved, customer_name=None, customer_phone=None), NOW)
    assert nobody.prepared is None


def test_outbound_is_said_only_beside_a_return():
    saved = quotation()
    out = {**saved.itinerary[0], "direction": "outbound", "leg": None}
    one = quotation_document.document(replace(saved, itinerary=[out]), NOW)
    assert not one.sections[0].heading.startswith("Outbound")
    back = {**out, "direction": "return", "origin": out["destination"], "destination": out["origin"]}
    both = quotation_document.document(replace(saved, itinerary=[out, back]), NOW)
    assert [section.heading.split(" · ")[0] for section in both.sections[:2]] == ["Outbound", "Return"]


def test_the_image_ends_below_the_footer_and_the_pdf_stays_a4():
    made = quotation_document.document(quotation(), NOW)
    data = render.pdf(made)
    full, pages = render.pages_png(data)
    trimmed, _ = render.pages_png(data, trim=True)
    height = lambda png: int.from_bytes(png[20:24], "big")
    assert pages == 1 and height(full) == 2339 and height(trimmed) < 2000
