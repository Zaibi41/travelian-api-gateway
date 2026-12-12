"""The hotel voucher of a confirmed Hotelbeds booking, drawn with ReportLab in the Travelian print design (itinerary_pdf).

Hotelbeds sends no voucher file: partners print their own. Its certification lists what a voucher must carry: hotel name
and address (and category, destination, phone), the holder's name, a guest name per room and children's ages, Hotelbeds'
booking reference and the agency reference, check-in and check-out, room type, board, the rate comments, and the
"Payable by" line naming the Hotelbeds company and its VAT number. Built when asked, never stored.
"""

from __future__ import annotations

import io
from dataclasses import dataclass, field
from datetime import date, datetime

from reportlab.lib.enums import TA_RIGHT
from reportlab.lib.pagesizes import A4
from reportlab.lib.units import mm
from reportlab.platypus import SimpleDocTemplate, Spacer, Table, TableStyle

from app.services.itinerary_pdf import (
    ASSETS, MUTED, NAVY, SOFT, TEAL, TRAVELIAN, _card, _fonts, _image, _p, _section, _travelian, pkt,
)


@dataclass
class Voucher:
    reference: str  # Travelian's
    supplier_reference: str  # Hotelbeds' booking reference
    hotel_name: str
    address: str | None
    city: str | None
    category: str | None
    phone: str | None
    check_in: date
    check_out: date
    room_type: str
    board: str
    holder: str
    rooms: list[dict]  # [{"adults", "children_ages", "guests": [{"first_name", "last_name"}]}]
    rate_comments: str | None = None
    cancellation: str | None = None
    supplier_name: str | None = None
    supplier_vat: str | None = None
    notes: list[str] = field(default_factory=list)


def _d(value: date) -> str:
    return value.strftime("%a %d %b %Y")


def render(doc: Voucher, now: datetime) -> bytes:
    buffer = io.BytesIO()
    page_w, page_h = A4
    margin = 14 * mm
    width = page_w - 2 * margin
    regular, _ = _fonts()

    def frame(canvas, document) -> None:
        canvas.saveState()
        canvas.setStrokeColor(NAVY)
        canvas.setLineWidth(4)
        canvas.rect(6 * mm, 6 * mm, page_w - 12 * mm, page_h - 12 * mm)
        canvas.setFillColor(NAVY)
        canvas.rect(6 * mm, 6 * mm, page_w - 12 * mm, 11 * mm, fill=1, stroke=0)
        canvas.setFillColorRGB(1, 1, 1)
        canvas.setFont(regular, 8.5)
        canvas.drawCentredString(page_w / 2, 10.5 * mm, f"{_travelian()['phone']}   ·   {_travelian()['email']}   ·   {TRAVELIAN['website']}")
        canvas.setFillColor(MUTED)
        canvas.setFont(regular, 7)
        canvas.drawString(margin, 19.5 * mm, f"Generated {pkt(now)}.")
        canvas.drawRightString(page_w - margin, 19.5 * mm, f"Page {document.page}")
        canvas.restoreState()

    header = Table([[_image(ASSETS / "travelian-logo.png", 15 * mm),
                     [_p("HOTEL VOUCHER", size=13, bold=True, color=NAVY, align=TA_RIGHT), Spacer(1, 2),
                      _p(f"Booking reference  {doc.reference}", size=9.5, bold=True, align=TA_RIGHT),
                      _p(f"Hotel confirmation  {doc.supplier_reference}", size=12, bold=True, color=TEAL, align=TA_RIGHT)]]],
                   colWidths=[width * 0.5, width * 0.5])
    header.setStyle(TableStyle([("VALIGN", (0, 0), (-1, -1), "MIDDLE"), ("LINEBELOW", (0, 0), (-1, 0), 1.2, NAVY),
                                ("LEFTPADDING", (0, 0), (-1, -1), 0), ("RIGHTPADDING", (0, 0), (-1, -1), 0), ("BOTTOMPADDING", (0, 0), (-1, -1), 8)]))

    half = (width - 0) / 2
    hotel_rows = [[_p(doc.hotel_name, size=12, bold=True, color=NAVY), ""]]
    if doc.category:
        hotel_rows.append([_p(doc.category, color=MUTED), ""])
    hotel_rows += [[_p("ADDRESS", size=7.5, bold=True, color=TEAL), _p("PHONE", size=7.5, bold=True, color=TEAL)],
                   [_p(", ".join(part for part in (doc.address, doc.city) if part) or "—"), _p(doc.phone or "—")]]
    stay_rows = [[_p(label, size=7.5, bold=True, color=TEAL) for label in ("CHECK-IN", "CHECK-OUT", "NIGHTS")],
                 [_p(_d(doc.check_in), bold=True), _p(_d(doc.check_out), bold=True), _p(str((doc.check_out - doc.check_in).days), bold=True)],
                 [_p(label, size=7.5, bold=True, color=TEAL) for label in ("ROOM", "BOARD", "ROOMS")],
                 [_p(doc.room_type), _p(doc.board), _p(str(len(doc.rooms)))]]
    guest_rows = [[_p(label, size=7.5, bold=True, color=TEAL) for label in ("ROOM", "GUESTS")]]
    for number, room in enumerate(doc.rooms, start=1):
        names = [f"{g['first_name']} {g['last_name']}" for g in room.get("guests") or []]
        ages = list(room.get("children_ages") or [])
        adults = int(room.get("adults") or 0)
        lines = names[:adults] + [f"{name} (child, age {age})" for name, age in zip(names[adults:], ages)]
        guest_rows.append([_p(str(number), bold=True), _p(", ".join(lines) or "—")])

    story = [header, Spacer(1, 4 * mm),
             _section("Hotel", width), _card(hotel_rows, [half, half]),
             _section("Stay", width), _card(stay_rows, [width / 3] * 3),
             _section("Guests", width), _p(f"Booking holder: {doc.holder}", bold=True), Spacer(1, 2 * mm),
             _card(guest_rows, [16 * mm, width - 16 * mm])]
    if doc.cancellation:
        story += [_section("Cancellation", width), _p(doc.cancellation)]
    if doc.rate_comments:
        story += [_section("Hotel remarks", width)] + [_p(line, size=8.5) for line in doc.rate_comments.split("\n")]
    if doc.supplier_name:
        story += [Spacer(1, 4 * mm),
                  _card([[_p(f"Payable by {doc.supplier_name}, acting as agent for the service operating company, details of which can be "
                             f"provided upon request. VAT: {doc.supplier_vat or '—'} Reference: {doc.supplier_reference}", size=8.5)]],
                        [width], extra=(("BACKGROUND", (0, 0), (-1, -1), SOFT),))]
    template = SimpleDocTemplate(buffer, pagesize=A4, leftMargin=margin, rightMargin=margin, topMargin=margin, bottomMargin=26 * mm,
                                 title=f"Travelian {doc.reference} hotel voucher", author="Travelian", subject="Hotel voucher", creator="Travelian")
    template.build(story, onFirstPage=frame, onLaterPages=frame)
    return buffer.getvalue()
