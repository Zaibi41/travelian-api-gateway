"""Visual snapshots of each document type (Umrah quotation, flight quotation, invoice, itinerary): the pages as PNG against the stored
ones in tests/snapshots/documents/. After a design change the owner approved: UPDATE_SNAPSHOTS=1 pytest tests/test_document_snapshots.py
and look at the new images before committing them. All data is made up."""

import io
import os
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace

import pytest
from PIL import Image, ImageChops, ImageStat

from app.db.quotations import Quotation
from app.documents import common, invoice as inv, itinerary as itin, quotation as qd, render
from app.schemas.pnr_converter import PnrInvoice
from app.services import airline_logos, itinerary_pdf, site_contact

STORED = Path(__file__).parent / "snapshots" / "documents"

now = datetime(2026, 12, 28, 9, 0, tzinfo=timezone.utc)
base = dict(share_token="t", agency_id=None, agency_name=None, created_by_user_id="u", currency="PKR", stored_status="draft",
            sent_at=None, accepted_at=None, revision=1, created_at=now, valid_until=now + timedelta(days=1), source="manual", prepared_by="Ali Raza")
def fl(d, o, dest, a, b, dur, airline="Saudia", num="SV739", **x):
    return {"direction": d, "origin": o, "destination": dest, "airline_name": airline, "flight_number": num, "departure_local": a,
            "arrival_local": b, "stops": 0, "duration_minutes": dur, "baggage": "2×23 kg", **x}
umrah = Quotation(id="1", number=10024, customer_name="Muhammad Waleed Khan", customer_phone="+92 300 1234567", customer_email="waleed@example.com", show_contact=True,
    search_request={"source": "manual", "show_per_person": True, "show_validity": True},
    itinerary=[fl("outbound", "LHE", "JED", "2027-03-10T03:15", "2027-03-10T06:25", 310), fl("return", "JED", "LHE", "2027-03-24T19:40", "2027-03-25T02:15", 275, num="SV738")],
    fare_minor=0, markup_minor=88500000, discount_minor=1500000, received_minor=30000000, show_balance=True, product="umrah",
    price_lines=[{"kind": "quad", "label": "Quad", "count": 2, "price_minor": 28500000, "cost_minor": 0}, {"kind": "child", "label": "Child", "count": 1, "price_minor": 24000000, "cost_minor": 0}, {"kind": "infant", "label": "Infant", "count": 1, "price_minor": 7500000, "cost_minor": 0}],
    package={"name": "15-Day Standard Umrah", "departure_date": "2027-03-10", "return_date": "2027-03-24", "departure_city": "Lahore",
             "makkah": {"name": "Makkah hotel name", "check_in": "2027-03-10", "check_out": "2027-03-18", "distance_m": 350, "meals": "Breakfast"},
             "madinah": {"name": "Madinah hotel name", "check_in": "2027-03-18", "check_out": "2027-03-24", "distance_m": 200, "meals": "Breakfast"},
             "inclusions": {"visa": True, "transport": True, "ziyarat": True, "ticket": True}, "transport_note": None},
    extra_lines=[{"kind": "visa", "country": "Saudi Arabia", "visa_type": "Umrah", "entries": "Single entry", "processing_time": "5 working days", "passengers": 4, "fee_minor": 0},
                 {"kind": "service", "name": "Private car · airport, hotels, Makkah ⇄ Madinah", "quantity": 1, "rate_minor": 4500000},
                 {"kind": "service", "name": "Ziyarat tour · Makkah and Madinah", "quantity": 1, "rate_minor": 1500000}],
    quote_terms="Prices are subject to availability at the time of booking. Visa approval is at the discretion of the embassy.", **base)
flight = Quotation(id="2", number=10031, customer_name="Ayesha Malik", customer_phone="+92 321 7654321", customer_email="ayesha@example.com", show_contact=True,
    search_request={"source": "manual", "show_per_person": True, "show_validity": True, "pnr": "6XK2LP",
                    "passengers": [{"name": "MALIK/AYESHA MRS", "type": "adult"}, {"name": "MALIK/HAMZA MR", "type": "adult"}, {"name": "MALIK/ZAINAB MISS", "type": "child"}]},
    itinerary=[fl("outbound", "LHE", "DXB", "2027-03-12T04:30", "2027-03-12T06:45", 195, "Emirates", "EK623", meal="Yes", refundable=True), fl("return", "DXB", "LHE", "2027-03-26T21:50", "2027-03-27T01:55", 185, "Emirates", "EK622", meal="Yes", refundable=False)],
    fare_minor=0, markup_minor=46200000, discount_minor=600000, tax_minor=250000, product="flight",
    price_lines=[{"kind": "adult", "label": "Adult", "count": 2, "price_minor": 16500000, "cost_minor": 0}, {"kind": "child", "label": "Child", "count": 1, "price_minor": 13200000, "cost_minor": 0}],
    extra_lines=[{"kind": "visa", "country": "United Arab Emirates", "visa_type": "Tourist", "entries": "30 days · single entry", "processing_time": "4 working days", "passengers": 3, "fee_minor": 3200000},
                 {"kind": "service", "name": "Dubai airport transfers", "quantity": 2, "rate_minor": 900000}],
    quote_terms="Fares are not held and may change until the ticket is issued.\nPlease check passport validity and visa rules before travel.", **base)
group = Quotation(id="3", number=10040, customer_name="Bilal Ahmed", customer_phone="+92 333 1112223", show_contact=True,
    search_request={"product": "group", "origin": "LHE", "destination": "JED", "departure_date": "2027-03-10", "return_date": "2027-03-24",
                    "adults": 2, "children": 1, "infants": 1, "cabin": "economy", "group": {"ticket_id": "x"},
                    "passenger_prices": [{"type": "ADT", "count": 2, "each_minor": 15000000}, {"type": "CHD", "count": 1, "each_minor": 12000000},
                                         {"type": "INF", "count": 1, "each_minor": 2000000}]},
    itinerary=[fl("outbound", "LHE", "JED", "2027-03-10T03:15", "2027-03-10T06:25", 310, baggage="7+20 kg", meal="Yes", refundable=False),
               fl("return", "JED", "LHE", "2027-03-24T19:40", "2027-03-25T02:15", 275, num="SV738", baggage="7+20 kg", meal="Yes", refundable=False)],
    fare_minor=44000000, markup_minor=200000, product="group", **{**base, "source": "group"})
body = PnrInvoice(text="x", invoice_number="INV-000045", bill_to_name="Ayesha Malik", bill_to_details="+92 321 7654321\nayesha@example.com\nHouse 12, Street 4, Lahore",
    lines=[{"description": "Air ticket · Adult", "amount_minor": 16500000, "quantity": 2}, {"description": "Air ticket · Child", "amount_minor": 13200000}], discount_minor=600000, amount_due_minor=15600000)
class A: bank_name, account_title, account_number, iban = "Bank name", "Account title", "0000000000", "PK00XXXX0000000000000000"
def conv():
    N = SimpleNamespace
    return N(flights=[N(origin=N(code="LHE"), destination=N(code="DXB"), departure_local="2027-03-12T04:30", arrival_local="2027-03-12T06:45", airline_code="EK", airline_name="Emirates", flight_number="623", duration_minutes=195)])


@pytest.fixture(autouse=True)
def fixed_sources(monkeypatch):
    monkeypatch.setattr(site_contact, "saved", lambda: None)
    monkeypatch.setattr(airline_logos, "logo_for", lambda code, name=None: (code, None))


def seg(direction, origin, destination, departure, arrival):
    return {"direction": direction, "origin": origin, "destination": destination, "departure_local": departure, "arrival_local": arrival,
            "airline_code": "9P", "airline_name": "Fly Jinnah", "flight_number": "9P700", "duration_minutes": 325, "stops": 0,
            "cabin": "Economy", "baggage": "20 kg", "meal": "No meal"}


trip = itinerary_pdf.Itinerary(
    reference="TRV-100", product="group_ticket", pnr="ABC123", booking_status="held", issuance_status="not_issued", payment_status="unpaid",
    created_at=now, hold_expires_at=now + timedelta(days=1), currency="PKR", total_minor=17600000, paid_minor=0,
    travelers=[itinerary_pdf.Traveler("ADT", "mr", "Ali", "Raza"), itinerary_pdf.Traveler("ADT", "mrs", "Sana", "Raza")],
    segments=[seg("outbound", "ISB", "JED", "2027-03-02T06:40", "2027-03-02T10:05"),
              seg("return", "JED", "ISB", "2027-03-21T11:05", "2027-03-21T18:05")], mark_not_ticketed=True)


def documents():
    return {"umrah-quotation": qd.document(umrah, now), "flight-quotation": qd.document(flight, now), "group-quotation": qd.document(group, now),
            "invoice": inv.from_pnr(body, conv(), [], common.brand(None), [A()], now, "6XK2LP"),
            "itinerary": itin.document(trip, now),
            "flight-booking": itin.document(replace(trip, product="flight", booking_print=True, customer="Ali Raza", customer_phone="+92 300 1234567"), now)}


def pages(document) -> list[Image.Image]:
    """Every page, small and grey: layout, text and blocks count; anti-aliasing differences between machines don't."""
    data = render.pdf(document)
    found, number, count = [], 1, 1
    while number <= count:
        image, count = render.pages_png(data, number, dpi=50)
        found.append(Image.open(io.BytesIO(image)).convert("L"))
        number += 1
    return found


@pytest.mark.parametrize("name", ["umrah-quotation", "flight-quotation", "group-quotation", "invoice", "itinerary", "flight-booking"])
def test_the_document_looks_like_its_snapshot(name):
    made = pages(documents()[name])
    if os.environ.get("UPDATE_SNAPSHOTS"):
        for old in STORED.glob(f"{name}-*.png"):
            old.unlink()
        for number, image in enumerate(made, 1):
            image.save(STORED / f"{name}-{number}.png", optimize=True)
    stored = sorted(STORED.glob(f"{name}-*.png"))
    assert len(made) == len(stored), "the number of pages changed"
    for image, path in zip(made, stored):
        expected = Image.open(path).convert("L")
        assert image.size == expected.size
        difference = ImageStat.Stat(ImageChops.difference(image, expected)).mean[0]
        assert difference < 1.5, f"{path.name} changed (mean difference {difference:.2f})"


def _booking_png(**changes):
    from app.services import itinerary_pdf as ip

    booking = replace(trip, product="flight", booking_print=True, customer="Ali Raza", **changes)
    return Image.open(io.BytesIO(ip.render_png(booking, now)))


def _blank_tail(image) -> int:
    """Rows of white under the last mark."""
    grey, row = image.convert("L"), image.height
    while row and grey.crop((0, row - 1, image.width, row)).getextrema()[0] >= 250:
        row -= 1
    return image.height - row


def test_a_short_booking_png_ends_below_the_footer_not_at_the_page_foot():
    for fare in (True, False):
        short = _booking_png(segments=trip.segments[:1], show_fare=fare)
        assert short.height < 1700
        assert 20 <= _blank_tail(short) <= 36  # 18px of a 794px page = 28px at 150 dpi


def test_a_booking_png_with_many_passengers_is_cut_off_nowhere():
    people = [itinerary_pdf.Traveler("ADT", "mr", f"Person{n}", "Raza") for n in range(9)]
    image = _booking_png(travelers=people)
    assert image.width == 1241 and 20 <= _blank_tail(image) <= 36


def test_the_booking_pnr_band_has_equal_columns_and_dividers():
    html = render.html(itin.document(replace(trip, product="flight", booking_print=True), now))
    assert html.count('class="pnr"') == 1
    assert "border-left:1px solid" in html
