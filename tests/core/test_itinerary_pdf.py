"""GET /v1/admin/bookings/{id}/itinerary.pdf (ReportLab layout): a PDF named after the booking reference, for
back-office users. Status banner per state (hold, paid not issued, issued), one block per flight outbound then return,
the selling price only, no supplier name, group id, cost or profit; a group booking only once Ticketed, with the
airline's final PNR (409 before); passport numbers masked (travelian#422). The text is read back with pdftotext."""

import re
import shutil
import subprocess
from dataclasses import replace
from datetime import timedelta
from types import SimpleNamespace

import pymupdf
import pytest

from app.core.field_visibility import NONE, BackOfficeUser
from app.db import booking_people
from tests.core.test_admin_bookings import NOW, STAFF_NAMES, SUPER_ADMIN, booking, client

pytestmark = pytest.mark.skipif(shutil.which("pdftotext") is None, reason="pdftotext (poppler-utils) reads the PDF text back")

STAFF = BackOfficeUser("u-2", "staff", NONE)
OUT = {"direction": "outbound", "origin": "ISB", "destination": "JED", "airline_name": "Fly Jinnah", "flight_number": "9P700",
       "departure_local": "2026-12-02T06:40", "arrival_local": "2026-12-02T10:05", "baggage": "10+20 kg", "meal": "No"}
BACK = {"direction": "return", "origin": "JED", "destination": "ISB", "airline_name": "Fly Jinnah", "flight_number": "9P701",
        "departure_local": "2026-12-21T11:05", "arrival_local": "2026-12-21T18:05", "baggage": "10+30 kg", "meal": "No"}
FLIGHT_HOLD = booking(41, status="held", payment_status="unpaid", ticket_status="not_issued", pnr="63B55C", provider="southair",
                      hold_expires_at=NOW + timedelta(hours=3), total_minor=8_800_000, supplier_cost_minor=8_500_000, itinerary=[OUT])
GROUP_PAID = booking(42, product="group", status="held", payment_status="paid", ticket_status="not_issued", pnr="4YB8HL-4VK1MF", provider="skypass",
                     total_minor=17_640_000, supplier_cost_minor=17_600_000, hold_expires_at=NOW + timedelta(minutes=30), itinerary=[OUT, BACK])
ISSUED = booking(43, status="ticket_issued", payment_status="paid", ticket_status="issued", pnr="6393B8", provider="southair", itinerary=[OUT, BACK],
                 total_minor=17_600_000, supplier_cost_minor=17_000_000)
GROUP_ONE_WAY = booking(44, product="group", status="held", payment_status="unpaid", ticket_status="not_issued", pnr="41SDS4", provider="dhillu_sahi",
                        hold_expires_at=NOW + timedelta(minutes=40), itinerary=[{**OUT, "origin": "LHE", "destination": "DMM", "airline_name": "PF",
                                                                                  "flight_number": "PF742", "meal": "0"}])
GROUP_TICKETED = booking(45, product="group", status="ticket_issued", payment_status="paid", ticket_status="issued", pnr="4YB8HL-4VK1MF",
                         provider="skypass", final_pnr="K7P2QX", total_minor=17_640_000, supplier_cost_minor=17_600_000, itinerary=[OUT, BACK])
GROUP_TICKETS = (lambda: people(traveler(0, "Ali", fare=8_820_000, ticket="2147483647011"), traveler(1, "Sana", fare=8_820_000, ticket="2147483647012"),
                                paid=17_640_000))


def traveler(position, first, last="Raza", kind="ADT", fare=8_800_000, ticket=None):
    return SimpleNamespace(position=position, passenger_type=kind, title="MR", first_name=first, last_name=last, id_type="PSPT",
                           document_number="ZU3124251", selling_minor=fare, ticket_number=ticket)


def people(*travelers, paid=0):
    return SimpleNamespace(customer=SimpleNamespace(first_name="Ali", last_name="Raza"), travelers=list(travelers),
                           payments=[SimpleNamespace(amount_minor=paid)] if paid else [])


def pdf_text(content: bytes, tmp_path) -> str:
    path = tmp_path / "itinerary.pdf"
    path.write_bytes(content)
    return subprocess.run(["pdftotext", "-layout", str(path), "-"], capture_output=True, text=True, check=True).stdout


def cell_text(content: bytes) -> str:
    """The PDF's words cell by cell, so text wrapped inside a table cell reads as one line."""
    with pymupdf.open(stream=content, filetype="pdf") as document:
        return " ".join(" ".join(page.get_text() for page in document).split())


def get(monkeypatch, reference, viewer=SUPER_ADMIN, who=None):
    api = client(monkeypatch, rows=[FLIGHT_HOLD, GROUP_PAID, ISSUED, GROUP_ONE_WAY, GROUP_TICKETED], viewer=viewer)
    monkeypatch.setattr(booking_people, "read", lambda ref: who)
    return api.get(f"/v1/admin/bookings/{reference}/itinerary.pdf")


def test_hold_pdf_status_banner_pkt_expiry_and_one_flight(monkeypatch, tmp_path):
    response = get(monkeypatch, "TRV-41", who=people(traveler(0, "Ali")))
    assert response.status_code == 200
    assert response.headers["content-type"] == "application/pdf"
    assert response.headers["content-disposition"] == 'attachment; filename="TRV-41.pdf"'
    assert response.content.startswith(b"%PDF-") and len(response.content) > 10_000
    text = pdf_text(response.content, tmp_path)
    assert "This is not a ticket." in text and "BOOKING EXPIRES" in text and re.search(r"\d{1,2} \w{3} 2026, 15:00", text)
    assert "TRV-41" in text and "63B55C" in text and "FLIGHT BOOKING" in text  # travelian#560: an unticketed flight
    assert "OUTBOUND" in text and "RETURN" not in text and "Islamabad (ISB)" in text and "Jeddah (JED)" in text
    cells = cell_text(response.content)
    assert "06:40" in cells and "10:05" in cells and "Fly Jinnah" in cells and "Hand Bag: 10 KG" in cells and "Checked Bag: 20 KG" in cells
    assert "Passenger names must match the passport." in text
    assert "Mr. Ali Raza" in text and "PKR 88,000" in text and "Travelian" in text and "+92 324 4440014" in text


def test_ticketed_group_return_shows_both_flights_the_final_pnr_and_the_selling_price_only(monkeypatch, tmp_path):
    text = pdf_text(get(monkeypatch, "TRV-45", who=GROUP_TICKETS()).content, tmp_path)
    assert "Ticketed" in text and "K7P2QX" in text and "4YB8HL" not in text
    assert "2147483647011" in text and "2147483647012" in text
    assert text.index("OUTBOUND") < text.index("RETURN") and "9P 701" in text
    assert "PKR 176,400" in text and "176,000" not in text and "Profit" not in text and "cost" not in text.lower()
    assert "skypass" not in text.lower() and not re.search(r"Group \d", text)


def test_issued_pdf_is_an_e_ticket_with_ticket_numbers(monkeypatch, tmp_path):
    who = people(traveler(0, "Ali", ticket="2147483647001"), traveler(1, "Sana", ticket="2147483647002"), paid=17_600_000)
    text = pdf_text(get(monkeypatch, "TRV-43", who=who).content, tmp_path)
    assert "FLIGHT ITINERARY" in text and "Ticketed" in text
    assert "2147483647001" in text and "2147483647002" in text and "PKR 176,000" in text and "Due" not in text


def test_a_group_itinerary_is_refused_until_ticketed(monkeypatch):
    for reference, who in (("TRV-44", people(traveler(0, "Ali"))),                                     # held, unpaid
                           ("TRV-42", people(traveler(0, "Ali", fare=8_820_000), traveler(1, "Sana", fare=8_820_000), paid=17_640_000))):  # paid
        response = get(monkeypatch, reference, who=who)
        assert response.status_code == 409
        assert response.json()["detail"] == "Available once the tickets are issued (final PNR)"


def test_a_ticketed_group_prints_the_final_pnr_for_every_viewer_and_never_the_supplier(monkeypatch, tmp_path):
    for viewer in (SUPER_ADMIN, STAFF_NAMES, STAFF):
        text = pdf_text(get(monkeypatch, "TRV-45", viewer=viewer, who=GROUP_TICKETS()).content, tmp_path)
        assert "K7P2QX" in text and "4YB8HL" not in text and "skypass" not in text.lower()
    assert "63B55C" in pdf_text(get(monkeypatch, "TRV-41", viewer=STAFF, who=people(traveler(0, "Ali"))).content, tmp_path)


def test_passport_numbers_are_masked_on_the_print_for_every_viewer(monkeypatch, tmp_path):
    for viewer in (SUPER_ADMIN, STAFF):
        text = pdf_text(get(monkeypatch, "TRV-41", viewer=viewer, who=people(traveler(0, "Ali"))).content, tmp_path)
        assert "ZU•••4251" in text and "ZU3124251" not in text


def test_three_travelers_and_names_beyond_latin(monkeypatch, tmp_path):
    who = people(traveler(0, "Naziran", "Bibi"), traveler(1, "Aysha", "Qamar"), traveler(2, "Ölüm", "Øresund Ñandú"))
    text = pdf_text(get(monkeypatch, "TRV-41", who=who).content, tmp_path)
    assert "Mr. Naziran Bibi" in text and "Mr. Aysha Qamar" in text and "Mr. Ölüm Øresund Ñandú" in text and "?" not in text


def test_unknown_booking_is_404_and_other_roles_are_refused(monkeypatch):
    assert get(monkeypatch, "TRV-NOPE").status_code == 404
    assert get(monkeypatch, "TRV-41", viewer=None).status_code == 403


def acknowledged(*travelers, paid=0):
    """A group booking whose events carry the stored non-refundable, non-changeable acknowledgement."""
    from app.db.booking_people import AuditEvent
    from app.services import group_terms
    who = people(*travelers, paid=paid)
    who.events = [AuditEvent("fare_terms_acknowledged", "u-1", NOW, group_terms.event_details())]
    return who


def test_group_pdf_carries_non_refundable_next_to_the_fare_and_the_full_line_in_the_terms_box(monkeypatch, tmp_path):
    who = acknowledged(traveler(0, "Ali", fare=8_820_000, ticket="2147483647011"), traveler(1, "Sana", fare=8_820_000, ticket="2147483647012"),
                       paid=17_640_000)
    text = " ".join(pdf_text(get(monkeypatch, "TRV-45", who=who).content, tmp_path).split())
    assert "Non-refundable · Non-changeable" in text
    assert "TERMS Group fares are non-refundable and non-changeable. Names and dates cannot be altered after booking." in text
    assert text.index("PKR 176,400") < text.index("Non-refundable · Non-changeable") < text.index("IMPORTANT")   # right under the fare


def test_a_booking_without_the_stored_term_has_no_terms_box(monkeypatch, tmp_path):
    text = pdf_text(get(monkeypatch, "TRV-41", who=people(traveler(0, "Ali"))).content, tmp_path)
    assert "Non-refundable" not in text and "Terms" not in text


def test_print_without_fare_has_no_money_at_all(monkeypatch, tmp_path):
    """Issue #18: the same itinerary / e-ticket, without the fare column and Total / Paid / Due."""
    who = people(traveler(0, "Ali", ticket="2147483647001"), traveler(1, "Sana", ticket="2147483647002"), paid=17_600_000)
    api = client(monkeypatch, rows=[FLIGHT_HOLD, GROUP_PAID, ISSUED, GROUP_ONE_WAY, GROUP_TICKETED], viewer=SUPER_ADMIN)
    monkeypatch.setattr(booking_people, "read", lambda ref: who)
    response = api.get("/v1/admin/bookings/TRV-43/itinerary.pdf?fare=false")
    assert response.status_code == 200 and response.headers["content-disposition"] == 'attachment; filename="TRV-43-no-fare.pdf"'
    text = pdf_text(response.content, tmp_path)
    assert "FLIGHT ITINERARY" in text and "2147483647001" in text and "Mr Ali Raza" in text
    assert "PKR " not in text and "Base fare" not in text and "Total" not in text and "Due" not in text
    with_fare = pdf_text(api.get("/v1/admin/bookings/TRV-43/itinerary.pdf").content, tmp_path)
    assert "PKR 176,000" in with_fare and "Total" in with_fare
    png = api.get("/v1/admin/bookings/TRV-43/itinerary.pdf?fare=false&format=png")
    assert png.headers["content-disposition"] == 'attachment; filename="TRV-43-itinerary-no-fare.png"'


# ---------- the website: GET /v1/public/bookings/{reference}/itinerary.pdf (the guest's private token) ----------

def public_get(monkeypatch, row, who, status, token="guest-token-123", agency=False):
    from fastapi.testclient import TestClient

    from app.db import bookings as booking_store
    from app.main import app
    from app.services import public_booking

    public_booking.PAY_LIMIT._hits.clear()
    public_booking.VIEW_LIMIT._hits.clear()
    from app.db import quotations as quotation_store

    monkeypatch.setattr(quotation_store, "sender", lambda agency_id: {"agency_name": "Sky Travels", "contact_phone": "+923001234567", "has_logo": False})
    if not agency:
        row = replace(row, agency_id=None, agency_name=None)  # a guest's own booking

    async def open_booking(reference, given):
        if given != "guest-token-123" or reference != row.booking_id:
            raise public_booking.PublicError(404, "Booking not found.", "not_found")
        return SimpleNamespace(status=status)

    monkeypatch.setattr(public_booking, "open_booking", open_booking)
    monkeypatch.setattr(public_booking, "_now", lambda: NOW)
    monkeypatch.setattr(booking_store, "read_booking", lambda reference: row if reference == row.booking_id else None)
    monkeypatch.setattr(booking_people, "read", lambda reference: who)
    return TestClient(app).get(f"/v1/public/bookings/{row.booking_id}/itinerary.pdf", headers={"X-Booking-Token": token})


def test_website_itinerary_of_an_unpaid_hold_shows_the_pnr_not_ticketed_and_pay_before(monkeypatch, tmp_path):
    response = public_get(monkeypatch, FLIGHT_HOLD, people(traveler(0, "Ali")), "held")
    assert response.status_code == 200 and response.headers["content-type"] == "application/pdf"
    assert response.headers["content-disposition"] == 'attachment; filename="TRV-41-itinerary.pdf"'
    text = pdf_text(response.content, tmp_path)
    assert "FLIGHT ITINERARY" in text and "On hold" in text and "TRV-41" in text
    assert "Islamabad (ISB)" in text and "06:40" in text and "9P 700" in text and "Mr Ali Raza" in text and "PKR 88,000" in text
    assert "PNR " in text and "63B55C" in text and "Not ticketed" in text                        # travelian#540
    assert "Pay before" in text and re.search(r"5 Nov 2026, 3:00 PM PKT", text) and "Ticket no" not in text
    assert "southair" not in text.lower() and "85,000" not in text                                     # no supplier or cost


@pytest.mark.parametrize("status, payment", [("held", "paid"), ("payment_received", "paid"), ("confirmed", "paid")])
def test_website_itinerary_of_a_paid_unissued_flight_shows_the_pnr_and_not_ticketed(monkeypatch, tmp_path, status, payment):
    paid = replace(FLIGHT_HOLD, status=status, payment_status=payment)
    who = people(traveler(0, "Ali", ticket="2147483647001"), paid=8_800_000)    # a number saved early still isn't printed
    text = pdf_text(public_get(monkeypatch, paid, who, "confirmed").content, tmp_path)
    assert "63B55C" in text and "Not ticketed" in text and "Paid, ticket pending" in text
    assert "Pay before" not in text and "2147483647001" not in text and "Ticket no" not in text


@pytest.mark.parametrize("changes, status", [
    ({"status": "expired"}, "expired"),
    ({"status": "cancelled"}, "released"),
    ({"hold_expires_at": NOW - timedelta(minutes=1)}, "expired"),                # lapsed, not yet marked by the expiry job
    ({"status": "paid_not_ticketed", "payment_status": "paid"}, "paid_not_ticketed"),
])
def test_website_itinerary_of_an_ended_hold_has_no_pnr(monkeypatch, tmp_path, changes, status):
    text = pdf_text(public_get(monkeypatch, replace(FLIGHT_HOLD, **changes), people(traveler(0, "Ali")), status).content, tmp_path)
    assert "63B55C" not in text and "PNR " not in text and "Pay before" not in text


@pytest.mark.parametrize("row", [GROUP_ONE_WAY, GROUP_PAID])
def test_website_group_hold_shows_no_supplier_pnr(monkeypatch, tmp_path, row):
    text = pdf_text(public_get(monkeypatch, row, people(traveler(0, "Ali")), "held").content, tmp_path)
    assert row.pnr.split("-")[0] not in text and "PNR " not in text and "Not ticketed" not in text


def test_the_admin_print_is_unchanged_by_the_website_wording(monkeypatch, tmp_path):
    assert "Not ticketed" not in pdf_text(get(monkeypatch, "TRV-41", who=people(traveler(0, "Ali"))).content, tmp_path)


def test_website_itinerary_of_an_issued_booking_is_the_e_ticket(monkeypatch, tmp_path):
    who = people(traveler(0, "Ali", ticket="2147483647001"), paid=17_600_000)
    text = pdf_text(public_get(monkeypatch, ISSUED, who, "issued").content, tmp_path)
    assert "Ticketed" in text and "6393B8" in text and "2147483647001" in text and "Not ticketed" not in text


def test_website_group_itinerary_never_shows_the_supplier_pnr(monkeypatch, tmp_path):
    held = pdf_text(public_get(monkeypatch, GROUP_ONE_WAY, people(traveler(0, "Ali")), "held").content, tmp_path)
    assert "41SDS4" not in held and "dhillu" not in held.lower() and "Lahore (LHE)" in held and "Dammam (DMM)" in held
    ticketed = pdf_text(public_get(monkeypatch, GROUP_TICKETED, GROUP_TICKETS(), "issued").content, tmp_path)
    assert "K7P2QX" in ticketed and "4YB8HL" not in ticketed


def test_website_itinerary_needs_the_private_token(monkeypatch):
    assert public_get(monkeypatch, FLIGHT_HOLD, people(traveler(0, "Ali")), "held", token="wrong-token-xyz").status_code == 404


def test_base_fare_and_taxes_print_only_when_the_booking_kept_them_and_they_add_up(monkeypatch, tmp_path):
    for total, shown in ((8_800_000, True), (9_000_000, False)):      # the second: staff changed the selling price since
        kept = booking(46, status="ticket_issued", payment_status="paid", ticket_status="issued", total_minor=total,
                       itinerary=[{**OUT, "fare_split": {"base_minor": 7_000_000, "total_minor": 8_800_000}}])
        api = client(monkeypatch, rows=[kept], viewer=SUPER_ADMIN)
        monkeypatch.setattr(booking_people, "read", lambda ref: people(traveler(0, "Ali")))
        text = pdf_text(api.get("/v1/admin/bookings/TRV-46/itinerary.pdf").content, tmp_path)
        assert ("Base fare" in text and "PKR 70,000" in text and "Taxes and fees" in text and "PKR 18,000" in text) is shown
        assert ("Base fare" in text) is shown


def test_unknown_meal_prints_nothing_and_stops_and_duration_print_when_stored(monkeypatch, tmp_path):
    flight = booking(47, status="ticket_issued", payment_status="paid", ticket_status="issued",
                     itinerary=[{**OUT, "meal": None, "duration_minutes": 205, "stops": 1, "stop_cities": ["DXB"]}])
    api = client(monkeypatch, rows=[flight], viewer=SUPER_ADMIN)
    monkeypatch.setattr(booking_people, "read", lambda ref: people(traveler(0, "Ali")))
    text = cell_text(api.get("/v1/admin/bookings/TRV-47/itinerary.pdf").content)
    assert "Meal" not in text and "meal" not in text and "3h 25m" in text and "1 stop (DXB)" in text


def test_an_expired_booking_prints_no_banner(monkeypatch, tmp_path):
    gone = booking(48, status="expired", payment_status="unpaid", ticket_status="not_issued", itinerary=[OUT])
    api = client(monkeypatch, rows=[gone], viewer=SUPER_ADMIN)
    monkeypatch.setattr(booking_people, "read", lambda ref: people(traveler(0, "Ali")))
    text = pdf_text(api.get("/v1/admin/bookings/TRV-48/itinerary.pdf").content, tmp_path)
    assert "has expired" not in text and "Please pay" not in text and "cancelled." not in text  # no banner


def test_the_email_link_downloads_the_itinerary_and_an_unknown_link_is_refused(monkeypatch, tmp_path):
    from fastapi.testclient import TestClient

    from app.db import bookings as booking_store
    from app.main import app
    from app.services import customer_emails, public_booking

    async def looked_up(reference):
        return SimpleNamespace(status="held")

    public_booking.SEARCH_LIMIT._hits.clear()
    monkeypatch.setattr(customer_emails, "booking_for_link", lambda token: "TRV-41" if token == "good-link-token" else None)
    monkeypatch.setattr(public_booking, "lookup_by_link", looked_up)
    monkeypatch.setattr(public_booking, "_now", lambda: NOW)
    monkeypatch.setattr(booking_store, "read_booking", lambda reference: replace(FLIGHT_HOLD, agency_id=None, agency_name=None))
    monkeypatch.setattr(booking_people, "read", lambda reference: people(traveler(0, "Ali")))
    api = TestClient(app)
    answer = api.get("/v1/public/booking-links/good-link-token/itinerary.pdf")
    assert answer.status_code == 200 and answer.headers["content-type"] == "application/pdf"
    text = pdf_text(answer.content, tmp_path)
    assert "TRV-41" in text and "63B55C" in text and "Not ticketed" in text and "Pay before" in text    # as the other route
    assert "ZU3124251" not in text and "southair" not in text.lower()
    assert api.get("/v1/public/booking-links/wrong-link-token/itinerary.pdf").status_code == 404


def test_an_agency_booking_downloaded_from_the_website_is_the_agencys_own_without_fare(monkeypatch, tmp_path):
    from app.db import agencies, agency_logos

    monkeypatch.setattr(agency_logos, "agency_name", lambda agency_id: "Sky Travels")
    monkeypatch.setattr(agency_logos, "get", lambda agency_id: None)
    monkeypatch.setattr(agencies, "footer_contact", lambda agency_id: ["+923001234567"])
    text = pdf_text(public_get(monkeypatch, FLIGHT_HOLD, people(traveler(0, "Ali")), "held", agency=True).content, tmp_path)
    assert "Sky Travels" in text and "+923001234567" in text and "travelian" not in text.lower() and "PKR " not in text
    assert "63B55C" in text and "Not ticketed" in text and "Pay before" in text
