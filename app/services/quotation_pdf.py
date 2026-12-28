"""A quotation as a PDF: the Travelian print design (app.services.itinerary_pdf), the flights as quoted and the total. Never printed: supplier names, supplier cost, margin, the fare/markup split, internal ids."""

from __future__ import annotations

import io
from datetime import datetime

from reportlab.lib import colors
from reportlab.lib.enums import TA_RIGHT
from reportlab.lib.pagesizes import A4
from reportlab.lib.units import mm
from reportlab.platypus import SimpleDocTemplate, Spacer, Table, TableStyle

from app.db import quotations as store
from app.db.quotations import Quotation
from app.services import itinerary_pdf as base
from app.services.quotations import _travelers_text, _trip, package_blocks, quoted_by, total_lines


def _shell(quotation: Quotation) -> base.Itinerary:
    """The itinerary object the shared flight block reads; a quotation has no booking, status or travelers."""
    # An agency's quotation prints that agency's own details in the footer (issue 373); a Travelian (staff) quotation prints Travelian's.
    contact = [value for value in (quotation.contact_phone, quotation.contact_email, quotation.website) if value] if quotation.agency_id else None
    return base.Itinerary(reference="", product="flight", pnr=None, booking_status="quotation", issuance_status=None, payment_status=None,
                          created_at=quotation.created_at, hold_expires_at=None, currency=quotation.currency, total_minor=quotation.total_minor,
                          paid_minor=None, segments=quotation.itinerary, kind="quotation", agency_contact=contact)


def render(quotation: Quotation, at: datetime) -> bytes:
    buffer = io.BytesIO()
    page_w, page_h = A4
    margin = 14 * mm
    width = page_w - 2 * margin
    regular, _ = base._fonts()
    shell = _shell(quotation)
    trip, travelers = _trip(quotation)
    expired = quotation.status(at) == "expired"

    def frame(canvas, document) -> None:
        canvas.saveState()
        canvas.setStrokeColor(base.NAVY)
        canvas.setLineWidth(4)
        canvas.rect(6 * mm, 6 * mm, page_w - 12 * mm, page_h - 12 * mm)
        canvas.setFillColor(base.NAVY)
        canvas.rect(6 * mm, 6 * mm, page_w - 12 * mm, 11 * mm, fill=1, stroke=0)
        canvas.setFillColor(colors.white)
        base.draw_footer_line(canvas, regular, page_w, base.footer_parts(shell.agency_contact))
        canvas.setFillColor(base.MUTED)
        canvas.setFont(regular, 7)
        canvas.drawString(margin, 19.5 * mm, f"Generated {base.pkt(at)}. Flight times are local at each airport.")
        canvas.drawRightString(page_w - margin, 19.5 * mm, f"Page {document.page}")
        canvas.restoreState()

    own = None
    if quotation.has_logo:  # the sending agency's own logo; a missing or unreadable one prints Travelian's
        found = store.logo_of(quotation.id)
        own = base._agency_logo(found[1], 15 * mm) if found else None
    if own is None:  # an agency's quotation never borrows Travelian's logo (travelian#422): its name stands in
        own = base._p(quoted_by(quotation), size=14, bold=True, color=base.NAVY) if quotation.agency_id else base._image(base.ASSETS / "travelian-logo.png", 15 * mm)
    logo = own
    right = [base._p("FARE QUOTATION", size=13, bold=True, color=base.NAVY, align=TA_RIGHT)]
    header = Table([[logo, right]], colWidths=[width * 0.5, width * 0.5])
    header.setStyle(TableStyle([("VALIGN", (0, 0), (-1, -1), "MIDDLE"), ("LINEBELOW", (0, 0), (-1, 0), 1.2, base.NAVY),
                                ("LEFTPADDING", (0, 0), (-1, -1), 0), ("RIGHTPADDING", (0, 0), (-1, -1), 0), ("BOTTOMPADDING", (0, 0), (-1, -1), 8)]))

    left = [base._p(quoted_by(quotation), size=10, bold=True, color=base.NAVY)]
    if quotation.customer_name:
        left.append(base._line("For", quotation.customer_name))
    left.append(base._line("Date", base.pkt(quotation.created_at)))
    side = [base._line("Travelers", _travelers_text(travelers)), base._line("Cabin", trip.cabin.replace("_", " ").capitalize())]
    story = [header, Spacer(1, 4 * mm)]
    if expired:
        story += [base._p("This quotation has expired. Ask for a new one.", size=11, bold=True, color=colors.HexColor("#7f1d1d")), Spacer(1, 3 * mm)]
    story += [base._section("Quotation", width), base._card([[left, side]], [width / 2, width / 2], [("LINEAFTER", (0, 0), (0, 0), 0.6, base.LINE)]),
              base._section("Flights", width)]
    story += [base._leg(shell, segment, width) for segment in quotation.itinerary]
    blocks = package_blocks(quotation)
    if blocks:
        story.append(base._section("Package", width))
        for block in blocks:
            story += [base._card([[[base._p(line, size=9, bold=row == 0, color=base.NAVY if row == 0 else base.TEXT)
                                     for row, line in enumerate(block)]]], [width]), Spacer(1, 2 * mm)]
    above, _, below = total_lines(quotation)
    story += [Spacer(1, 1 * mm), *(base._p(line, size=10, align=TA_RIGHT) for line in above)]
    total = Table([[base._p("Total" if above else "Total fare", size=11, bold=True, color=base.NAVY),
                    base._p(base.money(quotation.total_minor, quotation.currency), size=15, bold=True, color=base.NAVY, align=TA_RIGHT)]],
                  colWidths=[width * 0.5, width * 0.5])
    total.setStyle(TableStyle([("BACKGROUND", (0, 0), (-1, -1), base.SOFT), ("BOX", (0, 0), (-1, -1), 0.8, base.LINE), ("VALIGN", (0, 0), (-1, -1), "MIDDLE"),
                               ("LEFTPADDING", (0, 0), (-1, -1), 10), ("RIGHTPADDING", (0, 0), (-1, -1), 10), ("TOPPADDING", (0, 0), (-1, -1), 8),
                               ("BOTTOMPADDING", (0, 0), (-1, -1), 8), ("ROUNDEDCORNERS", [6, 6, 6, 6])]))
    story += [Spacer(1, 2 * mm), total]
    if below:
        story += [Spacer(1, 2 * mm), *(base._p(line, size=10, bold=True, align=TA_RIGHT) for line in below)]
    sender = quoted_by(quotation)
    SimpleDocTemplate(buffer, pagesize=A4, leftMargin=margin, rightMargin=margin, topMargin=margin, bottomMargin=26 * mm, title=f"{sender} fare quotation",
                      author=sender, subject="Fare quotation", creator=sender).build(story, onFirstPage=frame, onLaterPages=frame)
    return buffer.getvalue()
