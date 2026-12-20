"""A quotation as one portrait PNG, read on a phone without zooming or much scrolling: only the ticket details the customer
needs (issue 423, the same lines as the WhatsApp text), in one narrow column, 1080 px wide and as tall as it needs. Never printed: supplier names, supplier cost, margin, the
fare/markup split, internal ids. An agency's image carries only the agency's own name, logo and filled-in contact details."""

from __future__ import annotations

import io
import threading
from datetime import datetime

from reportlab.lib import colors
from reportlab.lib.enums import TA_CENTER, TA_LEFT
from reportlab.pdfgen.canvas import Canvas
from reportlab.platypus import Spacer, Table, TableStyle

from app.db import quotations as store
from app.db.quotations import Quotation
from app.services import group_terms, itinerary_pdf as base, quotations
from app.services.quotations import is_group, quoted_by

WIDTH, MARGIN, DPI = 360, 16, 216  # 360 pt at 216 dpi is 1080 px
INNER = WIDTH - 2 * MARGIN
# PyMuPDF must not run in two threads at once.
_RENDERING = threading.Lock()


def _text(value: str, size: float = 13, bold: bool = False, color=base.TEXT, align=TA_LEFT):
    return base._p(value, size=size, bold=bold, color=color, align=align, leading=size * 1.35)


def _box(rows: list, background=colors.white, border=base.LINE, widths=None, extra=()) -> Table:
    table = Table(rows, colWidths=widths or [INNER])
    table.setStyle(TableStyle([("BACKGROUND", (0, 0), (-1, -1), background), ("BOX", (0, 0), (-1, -1), 0.9, border),
                               ("ROUNDEDCORNERS", [8, 8, 8, 8]), ("VALIGN", (0, 0), (-1, -1), "TOP"),
                               ("LEFTPADDING", (0, 0), (-1, -1), 10), ("RIGHTPADDING", (0, 0), (-1, -1), 10),
                               ("TOPPADDING", (0, 0), (-1, -1), 3), ("BOTTOMPADDING", (0, 0), (-1, -1), 3),
                               ("TOPPADDING", (0, 0), (-1, 0), 8), ("BOTTOMPADDING", (0, -1), (-1, -1), 9), *extra]))
    return table


#: How each line of a flight (quotations.flight_lines) is set: size, bold, colour.
_STYLE = {"route": (17, True, base.NAVY), "airline": (quotations.AIRLINE_LINE[1], True, base.TEAL), "date": (13, False, base.TEXT),
          "times": (15, True, base.NAVY), "stops": (13, False, base.TEXT), "baggage": (13, False, base.TEXT)}


def _flight(flight: dict, group: bool) -> Table:
    return _box([[_text(text, *_STYLE[kind])] for kind, text in quotations.flight_lines(flight, group)])


def _logo(quotation: Quotation) -> tuple[object, bool]:
    """(the sender's logo, whether it is the name in words): an agency without a logo is named in words (never Travelian's mark
    on an agency's image)."""
    found = store.logo_of_agency(quotation.agency_id) if quotation.has_logo else None
    own = base._agency_logo(found[1], 42, INNER * 0.7) if found else None
    if own is not None:
        return own, False
    if quotation.agency_id:
        return _text(quoted_by(quotation), 18, True, base.NAVY), True
    return base._image(base.ASSETS / "travelian-logo.png", 42), False


def _story(quotation: Quotation, at: datetime) -> list:
    logo, named = _logo(quotation)
    story = [logo, Spacer(1, 8), _text("Fare quotation" if named else f"Fare quotation from {quoted_by(quotation)}", 13, True, base.NAVY)]
    if quotation.customer_name:
        story.append(_text(f"For {quotation.customer_name}", 12.5))
    story.append(Spacer(1, 8))
    if quotation.status(at) == "expired":
        story += [_text("This quotation has expired. Ask for a new one.", 13, True, colors.HexColor("#7f1d1d")), Spacer(1, 6)]
    group = is_group(quotation)
    for flight in quotation.itinerary:
        story += [_flight(flight, group), Spacer(1, 8)]
    party = quotations.party_line(quotation)
    if party:
        story.append(_text(party, 12.5))
    story.append(_text(quotations.price_line(quotation), 20, True, base.NAVY))
    if group:
        story += [Spacer(1, 8), _text(group_terms.TERM, 11.5)]
    return story


def _pdf(quotation: Quotation, at: datetime) -> bytes:
    buffer = io.BytesIO()
    canvas = Canvas(buffer, pagesize=(WIDTH, WIDTH))
    story = _story(quotation, at)
    heights = [flowable.wrapOn(canvas, INNER, 10_000)[1] for flowable in story]
    # An agency's quotation prints that agency's own details (issue 373); Travelian's prints Travelian's.
    contact = [quotation.contact_phone, quotation.contact_email, quotation.website] if quotation.agency_id else None
    footer = [_text(part, 12, color=colors.white, align=TA_CENTER) for part in base.footer_parts(contact)]
    footer_heights = [line.wrapOn(canvas, INNER, 10_000)[1] for line in footer]
    bar = sum(footer_heights) + 20 if footer else 8
    page = MARGIN + sum(heights) + MARGIN + bar
    canvas.setPageSize((WIDTH, page))
    top = page - MARGIN
    for flowable, height in zip(story, heights):
        top -= height
        flowable.drawOn(canvas, MARGIN, top)
    canvas.setFillColor(base.NAVY)
    canvas.rect(0, page - 6, WIDTH, 6, fill=1, stroke=0)
    canvas.rect(0, 0, WIDTH, bar, fill=1, stroke=0)
    top = bar - 10
    for line, height in zip(footer, footer_heights):
        top -= height
        line.drawOn(canvas, MARGIN, top)
    canvas.showPage()
    canvas.save()
    return buffer.getvalue()


def render(quotation: Quotation, at: datetime) -> bytes:
    pdf = _pdf(quotation, at)
    with _RENDERING:
        return base.to_png(pdf, dpi=DPI)
