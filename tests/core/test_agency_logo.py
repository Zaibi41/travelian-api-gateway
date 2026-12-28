import io

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from PIL import Image

from app.api.routes import agency_bookings, agency_logo
from app.api.routes.agency_dashboard import AgencyViewer, require_agency_user
from app.db import agencies, agency_logos, booking_people
from app.db import bookings as booking_store
from tests.core.test_agency_bookings import row
from tests.core.test_itinerary_pdf import people, traveler


def image(fmt="PNG", size=(120, 40), color=(200, 30, 30)):
    buffer = io.BytesIO()
    Image.new("RGB", size, color).save(buffer, fmt)
    return buffer.getvalue()


@pytest.fixture
def store(monkeypatch):
    held = {}
    monkeypatch.setattr(agency_logos, "get", lambda agency_id: held.get(agency_id))
    monkeypatch.setattr(agencies, "footer_contact", lambda agency_id: [])
    monkeypatch.setattr(agency_logos, "agency_name", lambda agency_id: "Sky Travels")
    monkeypatch.setattr(agency_logos, "put", lambda agency_id, data, user_id: held.__setitem__(agency_id, (agency_logos.check(data), data)))
    monkeypatch.setattr(agency_logos, "delete", lambda agency_id: held.pop(agency_id, None))
    return held


def client(role="agency_owner", agency="ag-1"):
    app = FastAPI()
    app.include_router(agency_logo.router, prefix="/v1")
    app.include_router(agency_bookings.router, prefix="/v1")
    app.dependency_overrides[require_agency_user] = lambda: AgencyViewer(user_id="u1", role=role, agency_id=agency)
    return TestClient(app)


def test_owner_sets_reads_and_removes_the_logo(store):
    api = client()
    assert api.get("/v1/agency/logo").status_code == 404
    assert api.put("/v1/agency/logo", content=image(), headers={"content-type": "image/png"}).status_code == 204
    got = api.get("/v1/agency/logo")
    assert got.status_code == 200 and got.headers["content-type"] == "image/png" and got.content == image()
    assert api.delete("/v1/agency/logo").status_code == 204
    assert api.get("/v1/agency/logo").status_code == 404


def test_staff_can_read_but_not_change_the_logo(store):
    store["ag-1"] = ("image/png", image())
    staff = client(role="agency_staff")
    assert staff.get("/v1/agency/logo").status_code == 200
    assert staff.put("/v1/agency/logo", content=image()).status_code == 403
    assert staff.delete("/v1/agency/logo").status_code == 403


def test_each_agency_sees_only_its_own_logo(store):
    store["ag-1"] = ("image/png", image())
    assert client(agency="ag-2").get("/v1/agency/logo").status_code == 404


def test_only_real_png_or_jpeg_images_under_the_size_limit(store):
    api = client()
    assert api.put("/v1/agency/logo", content=image("JPEG")).status_code == 204
    assert api.put("/v1/agency/logo", content=b"<svg onload=alert(1)></svg>").status_code == 422
    assert api.put("/v1/agency/logo", content=b"\x89PNG\r\n\x1a\nnot really").status_code == 422
    assert api.put("/v1/agency/logo", content=b"").status_code == 422
    assert api.put("/v1/agency/logo", content=image("PNG") + b"0" * agency_logos.MAX_BYTES).status_code == 413


def test_the_itinerary_prints_the_agency_logo_not_travelians(store, monkeypatch):
    monkeypatch.setattr(booking_store, "list_agency_dashboard_bookings", lambda agency_id: [row(1, status="hold", payment_status="unpaid", ticket_status=None)])
    monkeypatch.setattr(booking_people, "read", lambda ref: people(traveler(0, "Ali")))
    monkeypatch.setattr(agency_bookings.booking_people, "read", lambda ref: people(traveler(0, "Ali")))
    from app.db import quotations as quotation_store

    monkeypatch.setattr(quotation_store, "sender", lambda agency_id: {"agency_name": "Sky Travels", "has_logo": agency_id in store})
    api = client()
    without = api.get("/v1/agency/bookings/B1/itinerary.pdf")
    assert without.status_code == 200 and without.content.startswith(b"%PDF")
    api.put("/v1/agency/logo", content=image(size=(300, 90), color=(10, 200, 10)))
    with_logo = api.get("/v1/agency/bookings/B1/itinerary.pdf")
    assert with_logo.status_code == 200 and with_logo.content != without.content
    png = api.get("/v1/agency/bookings/B1/itinerary.pdf", params={"format": "png"})
    assert png.status_code == 200
    rendered = Image.open(io.BytesIO(png.content)).convert("RGB")
    assert any(pixel == (10, 200, 10) for pixel in rendered.crop((0, 0, rendered.width, 400)).getdata())
    assert api.get("/v1/agency/bookings/NOPE/itinerary.pdf").status_code == 404


def test_a_small_file_with_huge_dimensions_is_refused(store):
    api = client()
    assert api.put("/v1/agency/logo", content=image(size=(2001, 10))).status_code == 422
    assert api.put("/v1/agency/logo", content=image(size=(2000, 2000), color=(0, 0, 0))).status_code in (204, 413)  # 4M px is the limit
    assert api.put("/v1/agency/logo", content=image(size=(2000, 2001))).status_code == 422


def test_the_sale_invoice_is_the_agencys_own_and_never_for_a_cancelled_booking(store, monkeypatch):
    monkeypatch.setattr(booking_store, "list_agency_dashboard_bookings",
                        lambda agency_id: [row(1), row(2, status="cancelled"), row(3, total_minor=None)])
    monkeypatch.setattr(agency_bookings.booking_people, "read", lambda ref: people(traveler(0, "Ali")))
    monkeypatch.setattr(agency_logos, "agency_name", lambda agency_id: "Sky Travels")
    from app.db import quotations as quotation_store

    monkeypatch.setattr(quotation_store, "sender", lambda agency_id: {"agency_name": "Sky Travels", "has_logo": False})
    api = client()
    ok = api.get("/v1/agency/bookings/B1/invoice.pdf")
    assert ok.status_code == 200 and ok.content.startswith(b"%PDF")
    assert ok.headers["content-disposition"] == 'attachment; filename="B1-invoice.pdf"'
    import pymupdf

    with pymupdf.open(stream=ok.content, filetype="pdf") as pdf:
        text = "".join(page.get_text() for page in pdf)
    assert "INVOICE" in text and "Sky Travels" in text and "B1" in text
    assert "SooperFare" not in text and "supplier" not in text.lower().replace("supplier rules", "")
    assert api.get("/v1/agency/bookings/B2/invoice.pdf").status_code == 409
    assert api.get("/v1/agency/bookings/B3/invoice.pdf").status_code == 409
    assert api.get("/v1/agency/bookings/NOPE/invoice.pdf").status_code == 404
