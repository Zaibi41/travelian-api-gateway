"""The flight booking print (travelian#560)."""

from datetime import timedelta

from app.documents import itinerary, render
from app.services import itinerary_pdf as base
from tests.test_quotations import NOW

FLIGHT = {"direction": "outbound", "origin": "LHE", "destination": "JED", "departure_local": "2027-01-05T17:30",
          "arrival_local": "2027-01-05T21:45", "airline_code": "9P", "airline_name": "Fly Jinnah", "flight_number": "9P586", "stops": 0,
          "baggage": "20 kg checked"}


def booking(**changes) -> base.Itinerary:
    values = dict(reference="TRV-1", product="flight", pnr="ABC123", booking_status="held", issuance_status="not_issued",
                  payment_status="unpaid", created_at=NOW, hold_expires_at=NOW + timedelta(days=1), currency="PKR", total_minor=21_000_000,
                  paid_minor=0, segments=[FLIGHT], customer="Ali Raza", customer_phone="+92 300 1234567", booking_print=True,
                  travelers=[base.Traveler("ADT", "mr", "Ali", "Raza", "AB1234567", 11_000_000, "214-1"),
                             base.Traveler("CHD", "mstr", "Hamza", "Raza", None, 10_000_000, None, "3520212345600")])
    values.update(changes)
    return base.Itinerary(**values)


def page(doc: base.Itinerary) -> str:
    return render.html(itinerary.document(doc, NOW))


def test_an_unticketed_flight_prints_as_a_booking_with_masked_documents_and_no_ticket_number():
    found = page(booking())
    for shown in ("FLIGHT BOOKING", "This is not a ticket.", "Please pay before", "ABC123", "Master Hamza Raza", "AB•••4567",
                  "35•••••••••00", "Total price", "PKR 210,000", "Checked Bag:"):
        assert shown in found, shown
    for hidden in ("AB1234567", "3520212345600", "214-1", "Ticket no."):
        assert hidden not in found, hidden


def test_an_agencys_print_never_shows_what_the_agency_pays():
    assert "210,000" not in page(booking(agency_name="Al Noor"))
    quoted = page(booking(agency_name="Al Noor", customer_fare=("PKR", [("Adult", 2, 25_000_000)], 25_000_000)))
    assert "PKR 250,000" in quoted and "210,000" not in quoted and "Paid" not in quoted


def test_cancelled_says_so_expired_has_no_banner_and_a_ticketed_one_is_as_before():
    assert "This booking is cancelled." in page(booking(booking_status="cancelled"))
    expired = page(booking(booking_status="expired", hold_expires_at=NOW - timedelta(hours=1)))
    assert "cancelled." not in expired and "not active" not in expired and "Please pay" not in expired
    assert "FLIGHT ITINERARY" in page(booking(booking_status="ticket_issued"))
    assert "FLIGHT ITINERARY" in page(booking(booking_print=False))


def test_the_pnr_and_dates_are_one_box_and_the_customer_a_slim_to_line_without_booked_by():
    found = page(booking(booked_by="Sara Khan", booked_company="Travelian Private Limited"))
    assert 'class="pnrbox"' in found and found.count("This is not a ticket.") == 1
    for label in ("PNR", "Booked on", "Booking expires"):
        assert f'<span class="lbl">{label}</span>' in found
    assert '<span class="lbl">To</span><b>Ali Raza</b><span>+92 300 1234567</span>' in found
    assert "Booked by" not in found and 'class="band"' not in found and 'class="notice"' not in found


def test_a_missing_pnr_or_expiry_leaves_no_column_and_a_missing_contact_no_stray_dot():
    found = page(booking(pnr=None, hold_expires_at=None, customer_phone=""))
    assert "Booking expires" not in found and 'class="lbl">PNR<' not in found and "null" not in found and "None" not in found
    assert '<span class="lbl">Booked on</span>' in found and "<b>Ali Raza</b></div>" in found


def test_a_one_way_has_no_outbound_and_a_return_keeps_both_and_multi_city_its_legs():
    assert "Outbound" not in page(booking())
    back = {**FLIGHT, "direction": "return", "origin": "JED", "destination": "LHE", "departure_local": "2027-01-20T10:00"}
    both = page(booking(segments=[FLIGHT, back]))
    assert "Outbound" in both and "Return" in both
    multi = page(booking(segments=[{**FLIGHT, "leg": 1}, {**back, "direction": "outbound", "leg": 2}]))
    assert "Flight 1" in multi and "Flight 2" in multi and "Outbound" not in multi


def test_the_footer_names_who_booked_and_the_company_under_the_blue_line_and_follows_the_terms():
    found = page(booking(booked_by="Sara Khan", booked_company="Al Noor Travels"))
    assert '<p class="by">Sara Khan · Al Noor Travels</p>' in found
    assert found.index("Departure and arrival times") < found.index('class="ftr"')
    assert '<p class="by">Travelian Private Limited</p>' in page(booking(booked_company="Travelian Private Limited"))
    assert 'class="by"' not in page(booking())


def test_the_pdf_ends_under_the_footer_on_one_page_or_many():
    import pymupdf

    def pdf(doc):
        with pymupdf.open(stream=render.pdf(itinerary.document(doc, NOW)), filetype="pdf") as made:
            return made.page_count, made[-1].rect.height, made[-1].get_text()

    short = pdf(booking(booked_by="Sara Khan", booked_company="Travelian Private Limited"))
    assert short[0] == 1 and short[1] < 842 * 0.98 and "Sara Khan" in short[2]
    nine = [base.Traveler("ADT", "mr", f"Ali{n}", "Raza", "AB1234567", 1_000_000) for n in range(9)]
    many = pdf(booking(travelers=nine, booked_by="Sara Khan", booked_company="Travelian Private Limited"))
    assert many[0] == 2 and "Sara Khan" in many[2] and "Ali8" in "".join(
        p.get_text() for p in pymupdf.open(stream=render.pdf(itinerary.document(booking(travelers=nine), NOW)), filetype="pdf"))


def test_the_booker_is_the_user_and_the_company_travelian_the_agency_or_only_the_company_for_a_customer(monkeypatch):
    from types import SimpleNamespace

    from app.db import bookings

    def made(role, agency=None, name="Sara Khan", fallback=None):
        monkeypatch.setattr(bookings, "booker_of", lambda reference: (name, role))
        doc = booking()
        base.set_booker(doc, SimpleNamespace(booking_id="TRV-1", agency_name=agency), fallback)
        return doc.booked_by, doc.booked_company

    assert made("super_admin") == ("Sara Khan", "Travelian Private Limited")
    assert made("agency_owner", "Al Noor Travels") == ("Sara Khan", "Al Noor Travels")
    assert made("agency_staff", None, fallback="Al Noor Travels") == ("Sara Khan", "Al Noor Travels")
    assert made("customer") == (None, "Travelian Private Limited")
