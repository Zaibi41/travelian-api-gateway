"""Issue 373: an agency's own documents print the agency's own contact details in the footer, never Travelian's;
Travelian and staff documents keep Travelian's footer exactly."""

import pymupdf
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from pydantic import ValidationError

from app.api.routes import agency_bookings
from app.api.routes.agency_dashboard import AgencyViewer, require_agency_user
from app.db import agencies, agency_logos, booking_people
from app.db import bookings as booking_store
from app.db import quotations as quotation_store
from app.schemas.agencies import AgencyUpdate
from app.services import itinerary_pdf as base
from tests.documents import quotation_pdf
from tests.core.test_agency_bookings import row
from tests.core.test_itinerary_pdf import people, traveler
from tests.test_quotations import NOW, quotation

TRAVELIAN_LINE = ("info@travelian.pk", "www.travelian.pk", "+92 324 4440014")
FULL = ["+923001234567", "office@sky.example", "https://sky.example.pk"]


@pytest.fixture(autouse=True)
def builtin_travelian_details(monkeypatch):
    from app.services import site_contact

    monkeypatch.setattr(site_contact, "saved", lambda: None)


def text_of(content: bytes) -> str:
    with pymupdf.open(stream=content, filetype="pdf") as pdf:
        return "\n".join(page.get_text() for page in pdf)


def footer_of(content: bytes) -> str:
    """The text of the footer only: the last 18 mm that have text (a flight quotation's footer follows its terms, travelian#569)."""
    with pymupdf.open(stream=content, filetype="pdf") as pdf:
        page = pdf[0]
        bottom = max(word[3] for word in page.get_text("words"))
        bar = pymupdf.Rect(0, bottom - 18 * 72 / 25.4, page.rect.width, page.rect.height)
        return page.get_text(clip=bar).strip()


def test_footer_parts_rules():
    assert base.footer_parts(FULL) == FULL
    assert base.footer_parts(["+923001234567", "https://sky.example.pk"]) == ["+923001234567", "https://sky.example.pk"]
    assert base.footer_parts([]) == []                       # an agency with nothing filled in prints nothing
    parts = base.footer_parts(None)                           # a Travelian document
    assert parts == ["+92 324 4440014", "info@travelian.pk", "www.travelian.pk"]


def test_a_staff_or_travelian_quotation_keeps_travelians_footer():
    footer = footer_of(quotation_pdf(quotation(), NOW))
    assert all(part in footer for part in TRAVELIAN_LINE)


def test_an_agency_quotation_prints_only_the_agencys_filled_in_details():
    full = footer_of(quotation_pdf(quotation(agency_id="a-1", agency_name="Sky", contact_phone=FULL[0], contact_email=FULL[1], website=FULL[2]), NOW))
    assert "+923001234567" in full and "office@sky.example" in full and "https://sky.example.pk" in full
    assert full.index("+923001234567") < full.index("office@sky.example") < full.index("https://sky.example.pk")
    assert not any(part in full for part in TRAVELIAN_LINE)
    partial = footer_of(quotation_pdf(quotation(agency_id="a-1", agency_name="Sky", contact_email=FULL[1]), NOW))
    assert "office@sky.example" in partial and "+923001234567" not in partial and not any(part in partial for part in TRAVELIAN_LINE)
    none = footer_of(quotation_pdf(quotation(agency_id="a-1", agency_name="Sky"), NOW))
    assert not any(part in none for part in TRAVELIAN_LINE) and "@" not in none and "http" not in none and "+" not in none


def test_a_very_long_website_still_fits_the_footer_bar():
    site = "https://" + "a" * 150 + ".example.pk"
    content = quotation_pdf(quotation(agency_id="a-1", agency_name="Sky", website=site), NOW)
    with pymupdf.open(stream=content, filetype="pdf") as pdf:
        page = pdf[0]
        for block in page.get_text("dict")["blocks"]:
            for line in block.get("lines", []):
                assert line["bbox"][0] >= 0 and line["bbox"][2] <= page.rect.width


def client(monkeypatch, contact):
    monkeypatch.setattr(booking_store, "list_agency_dashboard_bookings", lambda agency_id: [row(1, status="hold", payment_status="unpaid", ticket_status=None)])
    monkeypatch.setattr(agency_bookings.booking_people, "read", lambda ref: people(traveler(0, "Ali")))
    monkeypatch.setattr(agency_logos, "get", lambda agency_id: None)
    monkeypatch.setattr(agency_logos, "agency_name", lambda agency_id: "Sky Travels")
    monkeypatch.setattr(agencies, "footer_contact", lambda agency_id: contact)
    monkeypatch.setattr(quotation_store, "sender", lambda agency_id: {"agency_name": "Sky Travels", "has_logo": False,
                                                                    **{key: value for key, value in zip(("contact_phone", "contact_email", "website"), contact)}})
    app = FastAPI()
    app.include_router(agency_bookings.router, prefix="/v1")
    app.dependency_overrides[require_agency_user] = lambda: AgencyViewer(user_id="u1", role="agency_owner", agency_id="ag-1")
    return TestClient(app)


@pytest.mark.parametrize("path", ["itinerary.pdf", "invoice.pdf"])
def test_agency_itinerary_and_invoice_print_the_agencys_details_never_travelians(monkeypatch, path):
    answer = client(monkeypatch, FULL).get("/v1/agency/bookings/B1/" + path)
    assert answer.status_code == 200
    content = answer.content
    footer = footer_of(content)
    assert all(part in footer for part in FULL)
    everything = text_of(content)
    assert not any(part in everything for part in TRAVELIAN_LINE)


@pytest.mark.parametrize("path", ["itinerary.pdf", "invoice.pdf"])
def test_agency_documents_with_no_details_print_no_contact_line_at_all(monkeypatch, path):
    everything = text_of(client(monkeypatch, []).get("/v1/agency/bookings/B1/" + path).content)
    assert not any(part in everything for part in TRAVELIAN_LINE)
    assert "+92 324" not in everything


def test_the_staff_itinerary_keeps_travelians_footer(monkeypatch):
    from tests.core.test_itinerary_pdf import get

    answer = get(monkeypatch, "TRV-41", who=people(traveler(0, "Ali")))
    assert answer.status_code == 200
    everything = text_of(answer.content)
    assert all(part in everything for part in TRAVELIAN_LINE)          # header: phone, email, website
    footer = footer_of(answer.content)
    assert "+92 324 4440014 info@travelian.pk www.travelian.pk 904-J2, Johar Town, Lahore" in " ".join(footer.split())


def agency_outputs(monkeypatch, contact):
    """Every itinerary and invoice an agency can download, as text."""
    api = client(monkeypatch, contact)
    for path in ("itinerary.pdf", "itinerary.pdf?fare=false", "invoice.pdf"):
        content = api.get("/v1/agency/bookings/B1/" + path).content
        with pymupdf.open(stream=content, filetype="pdf") as pdf:
            yield path, text_of(content) + " ".join(str(value) for value in pdf.metadata.values()), sum(len(page.get_images()) for page in pdf)


@pytest.mark.parametrize("contact", [FULL, []])
def test_no_agency_download_carries_travelians_brand_or_a_supplier_name(monkeypatch, contact):
    """travelian#422: no logo of Travelian's (no picture at all without an agency logo), no name, phone, email, website or
    address, and no supplier, in the text or the file's own metadata."""
    for path, everything, images in agency_outputs(monkeypatch, contact):
        assert "Sky Travels" in everything, path
        assert images == 0, path
        lowered = everything.lower()
        for word in ("travelian", "324 4440014", "johar town", "904-j2", "southair", "sooperfare", "airsialapi", "supplier"):
            assert word not in lowered.replace("supplier rules", ""), (path, word)


def test_the_agency_png_is_drawn_from_the_same_agency_document(monkeypatch):
    seen = []
    monkeypatch.setattr(base, "render_png", lambda document, now: seen.append(document) or b"png")
    assert client(monkeypatch, FULL).get("/v1/agency/bookings/B1/itinerary.pdf?format=png").content == b"png"
    assert seen[0].agency_contact == FULL and seen[0].agency_name == "Sky Travels" and seen[0].brand.logo is None


@pytest.mark.parametrize("value", ["https://sky.example.pk", "http://sky.example.pk/about?x=1", "HTTPS://Sky.Example", ""])
def test_website_accepts_http_urls_as_given_and_empty_clears(value):
    assert AgencyUpdate(expected_revision=1, website=value).website == value


@pytest.mark.parametrize("value", ["www.sky.pk", "ftp://sky.pk", "https://", "https://sky pk", "javascript:alert(1)", "https://" + "a" * 200, "https://a.pk\nx", 5])
def test_website_rejects_everything_else(value):
    with pytest.raises(ValidationError):
        AgencyUpdate(expected_revision=1, website=value)


def test_website_is_trimmed_and_blank_means_clear():
    assert AgencyUpdate(expected_revision=1, website="  https://sky.pk ").website == "https://sky.pk"
    assert AgencyUpdate(expected_revision=1, website="   ").website == ""


def test_phone_email_website_can_be_cleared_with_empty_but_never_with_null_and_name_cannot_be_cleared():
    update = AgencyUpdate(expected_revision=1, contact_phone="", contact_email="", website="")
    assert update.contact_phone == "" and update.contact_email == "" and update.website == ""
    for field in ("contact_phone", "contact_email", "website", "contact_name", "agency_name"):
        with pytest.raises(ValidationError):
            AgencyUpdate(expected_revision=1, **{field: None})
    for field in ("contact_name", "agency_name"):
        with pytest.raises(ValidationError):
            AgencyUpdate(expected_revision=1, **{field: ""})
