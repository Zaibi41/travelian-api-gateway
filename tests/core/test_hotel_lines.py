"""Priced hotel lines on manual quotes and PNR invoices: amount = rooms x nights x rate, computed here."""

from datetime import datetime, timezone
from types import SimpleNamespace

import pytest
from pydantic import ValidationError

from app.db.quotations import extra_amount
from app.documents import common, invoice
from app.schemas.pnr_converter import PnrInvoice
from app.services import site_contact

STAY = {"kind": "hotel", "hotel": "Synthetic Hotel", "city": "Dubai", "check_in": "2027-03-12", "check_out": "2027-03-16",
        "room_type": "Twin", "meal": "Breakfast", "rooms": 2, "rate_minor": 1_800_000}


def test_amount_is_rooms_times_nights_times_rate():
    assert extra_amount(STAY) == 2 * 4 * 1_800_000
    section = common.hotel_section([STAY], "PKR")
    assert [column.label for column in section.columns] == ["Hotel", "Stay", "Room / Meal", "Rooms", "Rate / night", "Amount"]
    assert section.rows[0][-1].main == "PKR 144,000"


def test_columns_with_no_data_are_left_out():
    section = common.hotel_section([{key: value for key, value in STAY.items() if key not in ("room_type", "meal", "city")}], "PKR")
    assert [column.label for column in section.columns] == ["Hotel", "Stay", "Rooms", "Rate / night", "Amount"]
    assert common.hotel_section([], "PKR") is None


def test_an_invoice_counts_its_hotel_stays():
    body = PnrInvoice(text="x", invoice_number="INV-1", bill_to_name="Sample", lines=[{"description": "Ticket", "amount_minor": 100}],
                      hotels=[STAY])
    assert body.items_total == 100 + 14_400_000


def test_a_stay_must_end_after_it_starts():
    with pytest.raises(ValidationError):
        PnrInvoice(text="x", invoice_number="INV-1", bill_to_name="Sample", lines=[{"description": "Ticket", "amount_minor": 100}],
                   hotels=[{**STAY, "check_out": STAY["check_in"]}])


def test_travelians_tagline_and_address_come_from_branding(monkeypatch):
    monkeypatch.setattr(site_contact, "saved", lambda: None)
    assert common.brand(None).tagline is None
    saved = site_contact.Contact("+92 300 1234567", "923001234567", "help@example.invalid", "Synthetic tagline", "1 Sample Road")
    monkeypatch.setattr(site_contact, "saved", lambda: saved)
    brand = common.brand(None)
    assert brand.tagline == "Synthetic tagline"
    assert ("address", "1 Sample Road") in brand.footer and [kind for kind, _ in brand.footer] == ["phone", "email", "website", "address"]


def test_the_invoice_is_one_table_with_qty_and_rate(monkeypatch):
    monkeypatch.setattr(site_contact, "saved", lambda: None)
    body = PnrInvoice(text="x", invoice_number="INV-2", bill_to_name="Sample", hotels=[STAY],
                      lines=[{"description": "Air ticket · Adult", "amount_minor": 100_000, "quantity": 2}])
    document = invoice.from_pnr(body, SimpleNamespace(flights=[]), [], common.brand(None), [], datetime.now(timezone.utc), None)
    (table,) = document.sections
    assert [column.label for column in table.columns] == ["#", "Description", "Qty", "Rate", "Amount"]
    assert [[cell.main for cell in row] for row in table.rows] == [
        ["1", "Air ticket · Adult", "2", "PKR 1,000", "PKR 2,000"],
        ["2", "Synthetic Hotel, Dubai", "8", "PKR 18,000", "PKR 144,000"]]
    assert table.rows[1][1].sub == ["12–16 Mar 2027 · 4 nights · 2 rooms · Twin · Breakfast"]
