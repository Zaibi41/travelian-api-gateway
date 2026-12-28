"""A quotation as one portrait PNG, 1080 px wide and as tall as it needs, read on a phone without zooming. The same page is
the PDF (quotation_pdf); what is on it is in quotation_page."""

from __future__ import annotations

import io
import threading
from datetime import datetime

from reportlab.lib import colors
from reportlab.lib.enums import TA_CENTER
from reportlab.pdfgen.canvas import Canvas

from app.db import quotations as store
from app.db.quotations import Quotation
from app.services import itinerary_pdf as base, quotation_page
from app.services.quotations import quoted_by

WIDTH, MARGIN, DPI = 360, 16, 216  # 360 pt at 216 dpi is 1080 px
INNER = WIDTH - 2 * MARGIN
# PyMuPDF must not run in two threads at once.
_RENDERING = threading.Lock()


def _logo(quotation: Quotation) -> tuple[object, bool]:
    """(the sender's logo, whether it is the name in words): an agency without a logo is named in words (never Travelian's mark
    on an agency's image)."""
    found = store.logo_of_agency(quotation.agency_id) if quotation.has_logo else None
    own = base._agency_logo(found[1], 34, INNER * 0.6) if found else None
    if own is not None:
        return own, False
    if quotation.agency_id:
        return None, True
    return base._image(base.ASSETS / "travelian-logo-transparent.png", 34), False


def _story(quotation: Quotation, at: datetime) -> list:
    logo, named = _logo(quotation)
    return quotation_page.story(quotation, at, logo, named)


def _pdf(quotation: Quotation, at: datetime) -> bytes:
    buffer = io.BytesIO()
    canvas = Canvas(buffer, pagesize=(WIDTH, WIDTH))
    story = _story(quotation, at)
    heights = [flowable.wrapOn(canvas, INNER, 10_000)[1] for flowable in story]
    # The bar at the foot, one line: an agency's own filled-in details (issue 373), Travelian's on Travelian's.
    contact = [quotation.contact_phone, quotation.contact_email, quotation.website] if quotation.agency_id else None
    line = " · ".join(base.footer_parts(contact))
    footer = [base._p(line, size=9, color=colors.white, align=TA_CENTER)] if line else []
    footer_heights = [part.wrapOn(canvas, INNER, 10_000)[1] for part in footer]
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
    canvas.setTitle(f"{quoted_by(quotation)} quotation")
    canvas.setAuthor(quoted_by(quotation))
    canvas.setSubject("Quotation")
    canvas.setCreator(quoted_by(quotation))
    canvas.showPage()
    canvas.save()
    return buffer.getvalue()


def render(quotation: Quotation, at: datetime) -> bytes:
    pdf = _pdf(quotation, at)
    with _RENDERING:
        return base.to_png(pdf, dpi=DPI)
