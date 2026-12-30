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
