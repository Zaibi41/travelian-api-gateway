"""A quotation as one portrait PNG, read on a phone without zooming: the PDF's content (app.services.quotation_pdf) laid out
in one narrow column, 1080 px wide and as tall as it needs. Never printed: supplier names, supplier cost, margin, the
fare/markup split, internal ids. An agency's image carries only the agency's own name, logo and filled-in contact details."""

from __future__ import annotations

import io
import threading
from datetime import datetime

from reportlab.lib import colors
from reportlab.lib.enums import TA_CENTER, TA_LEFT, TA_RIGHT
from reportlab.pdfgen.canvas import Canvas
from reportlab.platypus import Spacer, Table, TableStyle

from app.db import quotations as store
from app.db.quotations import Quotation
from app.services import baggage, group_terms, itinerary_pdf as base
from app.services.quotations import _travelers_text, _trip, is_group, quoted_by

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


def _bare(rows: list, widths: list, extra=()) -> Table:
    table = Table(rows, colWidths=widths)
    table.setStyle(TableStyle([("VALIGN", (0, 0), (-1, -1), "TOP"), ("LEFTPADDING", (0, 0), (-1, -1), 0), ("RIGHTPADDING", (0, 0), (-1, -1), 0),
                               ("TOPPADDING", (0, 0), (-1, -1), 1), ("BOTTOMPADDING", (0, 0), (-1, -1), 1), *extra]))
    return table


def _duration(minutes) -> str:
    return f"{minutes // 60}h {minutes % 60:02d}m" if isinstance(minutes, int) and minutes > 0 else ""


def _stops(flight: dict, group: bool) -> str:
    cities = flight.get("stop_cities") or []
    stops = flight.get("stops")
    if stops is None:
        if group and not cities:
            return ""  # a group fare doesn't say: nothing is claimed
        stops = len(cities)
    if stops == 0:
        return "Non-stop"
    via = ", ".join(base.city(code) or code for code in cities)
    return f"{stops} stop{'' if stops == 1 else 's'}" + (f" via {via}" if via else "")


def _refund_tag(refundable: bool) -> Table:
    background, border, ink = ("#e8f6ee", "#1f8a4c", "#14532d") if refundable else ("#fdecec", "#c0392b", "#7f1d1d")
    label = "Refundable" if refundable else "Non-refundable"
    tag = Table([[_text(label, 11, True, colors.HexColor(ink), TA_CENTER)]], colWidths=[110])
    tag.setStyle(TableStyle([("BACKGROUND", (0, 0), (-1, -1), colors.HexColor(background)), ("BOX", (0, 0), (-1, -1), 0.8, colors.HexColor(border)),
                             ("ROUNDEDCORNERS", [6, 6, 6, 6]), ("TOPPADDING", (0, 0), (-1, -1), 1), ("BOTTOMPADDING", (0, 0), (-1, -1), 4)]))
    tag.hAlign = "LEFT"
    return tag


def _flight(flight: dict, group: bool) -> Table:
    code, airline, number = base.airline_of(flight)
    origin, destination = (flight.get("origin") or "").upper(), (flight.get("destination") or "").upper()
    leg = flight.get("leg")
    direction = f"Flight {leg}" if isinstance(leg, int) and leg > 0 else "Return" if flight.get("direction") == "return" else "Outbound"
    inner = INNER - 20
    name = [_text(airline or "Airline not recorded", 14, True, base.NAVY)] + ([_text(f"Flight {number}", 12, True, base.TEAL)] if number else [])
    logo = base._airline_logo(code, airline, 26)
    logo_width = min(getattr(logo, "drawWidth", 40) if logo else 0, 72)
    if logo is not None and hasattr(logo, "drawWidth") and logo.drawWidth > 72:
        logo.drawHeight, logo.drawWidth = logo.drawHeight * 72 / logo.drawWidth, 72
    title = _bare([[logo, name]], [logo_width + 10, inner - logo_width - 10]) if logo else name

    def end(airport: str, when: str | None, align) -> list:
        day, clock = base._local(when)
        cells = [_text(clock, 22, True, base.NAVY, align)] if clock else [_text("Time not provided", 11, color=base.MUTED, align=align)]
        cells.append(_text(airport or "-", 14, True, base.NAVY, align))
        if base.city(airport):
            cells.append(_text(base.city(airport), 11.5, color=base.MUTED, align=align))
        if day:
            cells.append(_text(day, 11, color=base.MUTED, align=align))
        return cells

    times = _bare([[end(origin, flight.get("departure_local"), TA_LEFT), _text("→", 18, color=base.MUTED, align=TA_CENTER),
                    end(destination, flight.get("arrival_local"), TA_RIGHT)]], [inner * 0.42, inner * 0.16, inner * 0.42])
    rows = [[_text(f"{direction}  ·  {base.city(origin) or origin} to {base.city(destination) or destination}", 12, True, colors.white)],
            [title], [times]]
    journey = " · ".join(part for part in (_duration(flight.get("duration_minutes")), _stops(flight, group)) if part)
    if journey:
        rows.append([_text(journey, 12.5, True)])
    meal = base.meal(flight.get("meal"))
    for label, value in (("Fare", flight.get("fare_name")), ("Baggage", baggage.of_segment(flight).short()), ("Meal", meal)):
        if value:
            rows.append([_text(value if str(value).startswith(label) else f"{label}: {value}", 12.5)])
    if flight.get("refundable") is not None:
        rows.append([_refund_tag(bool(flight["refundable"]))])
    return _box(rows, widths=[INNER], extra=[("BACKGROUND", (0, 0), (-1, 0), base.TEAL), ("BOTTOMPADDING", (0, 0), (-1, 0), 8),
                                             ("TOPPADDING", (0, 1), (-1, 1), 8)])


def _logo(quotation: Quotation):
    """The sender's logo; an agency without one is named in words (never Travelian's mark on an agency's image)."""
    found = store.logo_of_agency(quotation.agency_id) if quotation.has_logo else None
    own = base._agency_logo(found[1], 42, INNER * 0.7) if found else None
    if own is not None:
        return own
    if quotation.agency_id:
        return _text(quoted_by(quotation), 18, True, base.NAVY)
    return base._image(base.ASSETS / "travelian-logo.png", 42)


def _story(quotation: Quotation, at: datetime) -> list:
    trip, travelers = _trip(quotation)
    story = [_logo(quotation), Spacer(1, 10), _text("FARE QUOTATION", 16, True, base.NAVY),
             _text(f"From {quoted_by(quotation)}", 12.5)]
    if quotation.customer_name:
        story.append(_text(f"For {quotation.customer_name}", 12.5, True))
    story += [_text(f"{_travelers_text(travelers)} · {trip.cabin.replace('_', ' ').capitalize()}", 12.5),
              _text(f"Date: {base.pkt(quotation.created_at)}", 11, color=base.MUTED), Spacer(1, 8)]
    if quotation.status(at) == "expired":
        story += [_text("This quotation has expired. Ask for a new one.", 13, True, colors.HexColor("#7f1d1d")), Spacer(1, 6)]
    group = is_group(quotation)
    for flight in quotation.itinerary:
        story += [_flight(flight, group), Spacer(1, 10)]
    story.append(_box([[_text("Total fare", 13, True, base.NAVY)],
                       [_text(base.money(quotation.total_minor, quotation.currency), 26, True, base.NAVY)],
                       [_text(f"Valid until {base.pkt(quotation.valid_until)}", 12, True, base.TEAL)]], background=base.SOFT))
    if group:
        story += [Spacer(1, 8), _text(group_terms.TERM, 11.5)]
    story += [Spacer(1, 8), _text("Flight times are local at each airport.", 11, color=base.MUTED)]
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
