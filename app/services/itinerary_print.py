"""The booking's itinerary print (travelian#422, the owner's approved design): A4 PDF, and a PNG laid out narrower so it
reads on a phone. Flights and Group Ticketing; the sale invoice keeps its own layout (itinerary_pdf).

Two brandings, one layout. A Travelian print: logo top left; phone, email and website top right; the address in the
footer. An agency's print (doc.agency_contact is not None): the agency's logo and name and only the contact details it
has filled in, never Travelian's logo, phone, email or address, and never a supplier name.

Passport numbers are masked (AB•••4567). Nothing is shown that the booking doesn't carry: no meal line when the meal is
unknown, no duration or stops unless stored, base fare and taxes only when the booking kept the airline's split.
"""

from __future__ import annotations

import io
from datetime import datetime

from reportlab.lib import colors
from reportlab.lib.enums import TA_CENTER, TA_LEFT, TA_RIGHT
from reportlab.lib.pagesizes import A4
from reportlab.pdfgen import canvas as pdfcanvas
from reportlab.platypus import HRFlowable, KeepTogether, SimpleDocTemplate, Spacer, Table, TableStyle

from app.core.titles import title_text
from app.services import baggage, flight_words
from app.services import itinerary_pdf as base
from app.services.email_templates import ADDRESS, pkt

NAVY, INK, BODY, MUTED = (colors.HexColor(c) for c in ("#00245D", "#1B2A41", "#33435B", "#5B6B82"))
LINE, BORDER, SOFT, RULE = (colors.HexColor(c) for c in ("#E3E8EF", "#D5DCE6", "#F6F8FB", "#C9D3E0"))
STATUS_INK = {"good": colors.HexColor("#0B6B3A"), "waiting": colors.HexColor("#7A4B00"), "bad": colors.HexColor("#8A1414")}

#: Wording from the approved design; the owner still has to confirm it.
IMPORTANT = ("Carry a valid passport and visa for your destination.",
             "Arrive at the airport at least 3 hours before departure.",
             "Flight times are local to each airport.")

A4_SIDE, A4_TOP = 33.0, 30.0
#: The PNG's page: narrow, so the same type sizes are readable when a phone shows the image at screen width.
PHONE_WIDTH, PHONE_SIDE, PNG_PIXELS = 420.0, 18.0, 1240


def mask(number: str) -> str:
    """'AB1234567' -> 'AB•••4567'; a short number keeps less."""
    value = number.strip()
    if len(value) > 6:
        return f"{value[:2]}•••{value[-4:]}"
    return f"{value[:1]}•••{value[-2:]}" if len(value) > 3 else "•••"


def _p(text: str, size: float = 9.75, bold: bool = False, color=INK, align=TA_LEFT, leading: float | None = None):
    return base._p(text, size=size, bold=bold, color=color, align=align, leading=leading or size * 1.45)


def _flat(rows, widths, extra=()) -> Table:
    """A table with no padding or lines of its own."""
    table = Table(rows, colWidths=widths)
    table.setStyle(TableStyle([("VALIGN", (0, 0), (-1, -1), "MIDDLE"), ("LEFTPADDING", (0, 0), (-1, -1), 0), ("RIGHTPADDING", (0, 0), (-1, -1), 0),
                               ("TOPPADDING", (0, 0), (-1, -1), 0), ("BOTTOMPADDING", (0, 0), (-1, -1), 0), *extra]))
    return table


def _is_agency(doc: base.Itinerary) -> bool:
    return doc.agency_contact is not None


def _brand_name(doc: base.Itinerary) -> str:
    return (doc.agency_name or "") if _is_agency(doc) else base.TRAVELIAN["name"]


def _contacts(doc: base.Itinerary) -> list[str]:
    """Phone, email, website: the agency's filled-in ones only, else Travelian's."""
    return base.footer_parts(doc.agency_contact)


def _header(doc: base.Itinerary, width: float) -> Table:
    if _is_agency(doc):
        name = _p(doc.agency_name or "", size=13.5, bold=True, color=NAVY)
        logo = base._agency_logo(doc.logo, 34.5, min(105.0, width * 0.3)) if doc.logo else None
        if logo is not None:
            gap = logo.drawWidth + 9
            left = _flat([[logo, name]], [gap, width * 0.6 - gap])
        else:
            left = name
        lines = _contacts(doc)
        right = [_p(part, size=9, bold=index == 0, color=NAVY if index == 0 else BODY, align=TA_RIGHT) for index, part in enumerate(lines)]
    else:
        phone, email, website = _contacts(doc)
        left = base._image(base.ASSETS / "travelian-logo.png", 34.5)
        right = [_p(phone, size=9, bold=True, color=NAVY, align=TA_RIGHT), _p(f"{email} · {website}", size=9, color=BODY, align=TA_RIGHT)]
    split = 0.6 if _is_agency(doc) else 0.4
    table = _flat([[left, right or ""]], [width * split, width * (1 - split)])
    table.setStyle(TableStyle([("LINEBELOW", (0, 0), (-1, 0), 2.25, NAVY), ("BOTTOMPADDING", (0, 0), (-1, -1), 12)]))
    return table


def _title(doc: base.Itinerary, now: datetime, width: float) -> Table:
    left = [_p("Flight itinerary", size=19.5, bold=True, color=NAVY), _p(f"Issued {pkt(now)}", color=MUTED)]
    right = [_p("Booking ref", size=9, color=MUTED, align=TA_RIGHT), _p(doc.reference, size=13.5, bold=True, color=NAVY, align=TA_RIGHT)]
    return _flat([[left, right]], [width * 0.6, width * 0.4], [("VALIGN", (0, 0), (-1, -1), "BOTTOM")])


def _status(doc: base.Itinerary, now: datetime) -> tuple[str, str, str]:
    """(word, tone, the pay-before time under it). No expired or cancelled banner: the status box says it."""
    state = doc.state
    if state == "issued":
        return "Ticketed", "good", ""
    if state == "closed":
        return {"cancelled": "Cancelled", "expired": "Expired"}.get(doc.booking_status, "Not active"), "bad", ""
    if state == "paid":
        return "Paid, ticket pending", "waiting", ""
    if doc.booking_status == "requested":
        return "Request received", "waiting", ""
    live = doc.hold_expires_at and doc.hold_expires_at > now
    return "On hold", "waiting", pkt(doc.hold_expires_at) if live else ""


def _boxes(doc: base.Itinerary, now: datetime, width: float) -> Table:
    word, tone, under = _status(doc, now)
    status = [_p("Status", size=9, color=MUTED), _p(word, bold=True, color=STATUS_INK[tone])]
    if doc.mark_not_ticketed:
        status.append(_p("Not ticketed", bold=True, color=STATUS_INK[tone]))
    status += ([_p("Pay before", size=8.5, color=STATUS_INK[tone]), _p(under, size=8.5, bold=True, color=STATUS_INK[tone])] if under else [])
    boxes = [status]
    if doc.pnr:
        boxes.append([_p("Airline PNR", size=9, color=MUTED), _p(doc.pnr, bold=True)])
    boxes.append([_p("Booked by", size=9, color=MUTED), _p(_brand_name(doc) or "-", bold=True)])
    gap, count = 9.0, len(boxes)
    cell = (width - gap * (count - 1)) / count
    row, widths = [], []
    for index, box in enumerate(boxes):
        if index:
            row.append("")
            widths.append(gap)
        row.append(box)
        widths.append(cell)
    table = Table([row], colWidths=widths)
    table.setStyle(TableStyle([("VALIGN", (0, 0), (-1, -1), "TOP"), ("LEFTPADDING", (0, 0), (-1, -1), 0), ("RIGHTPADDING", (0, 0), (-1, -1), 0),
                               *[("BACKGROUND", (index * 2, 0), (index * 2, 0), SOFT) for index in range(count)],
                               *[("LEFTPADDING", (index * 2, 0), (index * 2, 0), 10) for index in range(count)],
                               ("TOPPADDING", (0, 0), (-1, -1), 6), ("BOTTOMPADDING", (0, 0), (-1, -1), 7)]))
    return table


def _flight(segment: dict, width: float) -> KeepTogether:
    code, airline, number = base.airline_of(segment)
    origin, destination = (segment.get("origin") or "").upper(), (segment.get("destination") or "").upper()
    leg = segment.get("leg")
    direction = f"Flight {leg}" if isinstance(leg, int) and leg > 0 else "Return" if segment.get("direction") == "return" else "Departure"

    def moment(value) -> datetime | None:
        try:
            return datetime.fromisoformat(str(value))
        except ValueError:
            return None

    departs, arrives = moment(segment.get("departure_local")), moment(segment.get("arrival_local"))
    title = direction + (f" · {departs:%a, %d %b %Y}" if departs else "")
    who = " · ".join(part for part in (airline or "Airline not recorded", number) if part)
    logo = base._airline_logo(code, airline, 13)
    inner = width - 24
    name = _p(who, bold=True, color=colors.white, align=TA_RIGHT)
    if logo is not None:
        logo_width = getattr(logo, "drawWidth", None) or sum(getattr(logo, "_colWidths", None) or [28])
        chip = Table([[logo]], colWidths=[logo_width + 6])
        chip.setStyle(TableStyle([("BACKGROUND", (0, 0), (-1, -1), colors.white), ("LEFTPADDING", (0, 0), (-1, -1), 3), ("RIGHTPADDING", (0, 0), (-1, -1), 3),
                                  ("TOPPADDING", (0, 0), (-1, -1), 1.5), ("BOTTOMPADDING", (0, 0), (-1, -1), 1.5), ("ROUNDEDCORNERS", [3, 3, 3, 3])]))
        bar = _flat([[_p(title, bold=True, color=colors.white), chip, name]], [inner * 0.52, logo_width + 12, inner * 0.48 - logo_width - 12])
    else:
        bar = _flat([[_p(title, bold=True, color=colors.white), name]], [inner * 0.45, inner * 0.55])

    def end(airport: str, when: datetime | None, terminal, align, day_differs: bool = False) -> list:
        cells = [_p(f"{when:%H:%M}" if when and "T" in str(segment.get("departure_local") or "") else "Time not provided",
                    size=19.5 if when else 9, bold=bool(when), color=NAVY if when else MUTED, align=align, leading=23 if when else None)]
        city = base.city(airport)
        cells.append(_p(f"{airport or '-'} · {city}" if city else airport or "-", bold=True, align=align))
        if day_differs and when:
            cells.append(_p(f"{when:%a, %d %b %Y}", size=9, color=MUTED, align=align))
        if terminal:
            cells.append(_p(f"Terminal {terminal}", size=9, color=MUTED, align=align))
        return cells

    middle = []
    if flight_words.duration(segment.get("duration_minutes")):
        middle.append(_p(flight_words.duration(segment.get("duration_minutes")), color=MUTED, align=TA_CENTER))
    middle.append(HRFlowable(width="100%", thickness=1.5, color=RULE, spaceBefore=4, spaceAfter=4))
    if flight_words.stops(segment):
        middle.append(_p(flight_words.stops(segment), align=TA_CENTER))

    details = []
    if segment.get("cabin"):
        details.append(f"Cabin: {str(segment['cabin']).replace('_', ' ').title()}")
    details.append(f"Baggage: {baggage.of_segment(segment).short()}")
    meal = base.meal(segment.get("meal"))
    if meal != "Meal info not available":
        details.append("Meal: " + {"Meal included": "Included", "No meal": "No meal"}.get(meal, meal))

    third = (width - 24) / 3.2
    times = _flat([[end(origin, departs, segment.get("departure_terminal"), TA_LEFT), middle,
                    end(destination, arrives, segment.get("arrival_terminal"), TA_RIGHT, bool(departs and arrives and departs.date() != arrives.date()))]],
                  [third, third * 1.2, third])
    card = Table([[bar], [times], [_p("    ·    ".join(details), color=BODY)]], colWidths=[width])
    card.setStyle(TableStyle([("BOX", (0, 0), (-1, -1), 0.8, BORDER), ("ROUNDEDCORNERS", [7, 7, 7, 7]), ("BACKGROUND", (0, 0), (-1, 0), NAVY),
                              ("LINEABOVE", (0, 2), (-1, 2), 0.8, LINE), ("LEFTPADDING", (0, 0), (-1, -1), 12), ("RIGHTPADDING", (0, 0), (-1, -1), 12),
                              ("TOPPADDING", (0, 0), (-1, -1), 6), ("BOTTOMPADDING", (0, 0), (-1, -1), 7), ("TOPPADDING", (0, 1), (-1, 1), 12),
                              ("BOTTOMPADDING", (0, 1), (-1, 1), 12)]))
    return KeepTogether([card, Spacer(1, 9)])


def _passengers(doc: base.Itinerary, width: float) -> Table:
    issued = doc.state == "issued"
    passport = doc.show_passport
    head = ["Name", "Type"] + (["Passport"] if passport else []) + (["Ticket no."] if issued else [])
    rows = [[_p(text, bold=True, color=colors.white) for text in head]]
    for traveler in doc.travelers:
        name = " ".join(part for part in (title_text(traveler.title), traveler.first_name, traveler.last_name) if part)
        row = [_p(name, bold=True), _p(base.TYPE_LABEL.get(traveler.passenger_type, traveler.passenger_type))]
        if passport:
            row.append(_p(mask(traveler.passport) if traveler.passport else "-"))
        if issued:
            row.append(_p(traveler.ticket_number or "-"))
        rows.append(row)
    if not doc.travelers:
        rows.append([_p("Travelers not recorded", color=MUTED)] + [""] * (len(head) - 1))
    shares = [1.8, 0.8] + ([1.15] if passport else []) + ([1.65] if issued else [])
    # One background across the whole header row and no rounded corners, so nothing can notch it between two columns.
    table = Table(rows, colWidths=[width * share / sum(shares) for share in shares], repeatRows=1)
    table.setStyle(TableStyle([("BACKGROUND", (0, 0), (-1, 0), NAVY), ("BOX", (0, 1), (-1, -1), 0.8, LINE), ("LINEBELOW", (0, 1), (-1, -1), 0.8, LINE),
                               ("VALIGN", (0, 0), (-1, -1), "MIDDLE"), ("LEFTPADDING", (0, 0), (-1, -1), 9), ("RIGHTPADDING", (0, 0), (-1, -1), 6),
                               ("TOPPADDING", (0, 0), (-1, -1), 5), ("BOTTOMPADDING", (0, 0), (-1, -1), 6)]))
    return table


def _fare(doc: base.Itinerary, width: float) -> Table:
    """The fare box. The amounts are the booking's own (from the gateway's data); nothing is estimated."""
    total, paid = doc.total_minor, doc.paid_minor or 0
    due = max((total or 0) - paid, 0)
    rows = []
    if doc.fare_split and total is not None:
        rows += [("Base fare", doc.fare_split[0]), ("Taxes and fees", doc.fare_split[1])]
    rows.append(("Total", total))
    if paid and due:
        rows += [("Paid", paid), ("Due", due)]
    if doc.card_fee_minor:
        rows.append(("Card fee paid", doc.card_fee_minor))
    cells, strong = [], []
    for index, (label, amount) in enumerate(rows):
        big = label == "Total"
        if big:
            strong.append(index)
        cells.append([_p(label, size=12 if big else 9.75, bold=big, color=NAVY if big else MUTED),
                      _p(base.money(amount, doc.currency), size=12 if big else 9.75, bold=big, color=NAVY if big else INK, align=TA_RIGHT)])
    box = min(225.0, width)
    table = Table(cells, colWidths=[box * 0.5, box * 0.5])
    table.setStyle(TableStyle([("BOX", (0, 0), (-1, -1), 0.8, BORDER), ("ROUNDEDCORNERS", [7, 7, 7, 7]), ("LINEBELOW", (0, 0), (-1, -2), 0.8, LINE),
                               ("VALIGN", (0, 0), (-1, -1), "MIDDLE"), ("LEFTPADDING", (0, 0), (-1, -1), 12), ("RIGHTPADDING", (0, 0), (-1, -1), 12),
                               ("TOPPADDING", (0, 0), (-1, -1), 6), ("BOTTOMPADDING", (0, 0), (-1, -1), 6)]))
    table.hAlign = "RIGHT"
    return table


def _soft_box(title: str, lines: list[str], width: float, bullet: str = "•") -> Table:
    cells = [[_p(title, bold=True, color=NAVY), ""]] + [[_p(bullet, color=BODY), _p(line, color=BODY, leading=15)] for line in lines]
    table = Table(cells, colWidths=[24, width - 24])
    table.setStyle(TableStyle([("SPAN", (0, 0), (1, 0)), ("BACKGROUND", (0, 0), (-1, -1), SOFT), ("BOX", (0, 0), (-1, -1), 0.8, LINE),
                               ("ROUNDEDCORNERS", [7, 7, 7, 7]), ("VALIGN", (0, 0), (-1, -1), "TOP"), ("LEFTPADDING", (0, 0), (-1, -1), 12),
                               ("LEFTPADDING", (1, 1), (1, -1), 0), ("RIGHTPADDING", (0, 0), (0, -1), 0), ("TOPPADDING", (0, 0), (-1, -1), 1),
                               ("BOTTOMPADDING", (0, 0), (-1, -1), 1), ("TOPPADDING", (0, 0), (-1, 0), 10), ("BOTTOMPADDING", (0, 0), (-1, 0), 4),
                               ("BOTTOMPADDING", (0, -1), (-1, -1), 10)]))
    return table


def _footer_line(doc: base.Itinerary) -> str:
    parts = [_brand_name(doc), *_contacts(doc)[: None if _is_agency(doc) else 2]]
    if not _is_agency(doc):
        parts.append(ADDRESS)
    return " · ".join(part for part in parts if part)


def _story(doc: base.Itinerary, now: datetime, width: float) -> list:
    story = [_header(doc, width), Spacer(1, 15), _title(doc, now, width), Spacer(1, 15), _boxes(doc, now, width), Spacer(1, 15)]
    story += [_flight(segment, width) for segment in doc.segments] or [_p("Flight details were not recorded for this booking.", color=MUTED)]
    story += [Spacer(1, 6), KeepTogether([_p("Passengers", bold=True, color=NAVY), Spacer(1, 4), _passengers(doc, width)])]
    if doc.show_fare:
        story += [Spacer(1, 15), _fare(doc, width)]
    if doc.fare_note:
        story += [Spacer(1, 4), _p(doc.fare_note, size=9, bold=True, color=NAVY, align=TA_RIGHT)]
    if doc.terms:
        story += [Spacer(1, 15), _soft_box("Terms", list(doc.terms), width)]
    story += [Spacer(1, 15), _soft_box("Important information", list(IMPORTANT), width)]
    return story


def _document(buffer, doc: base.Itinerary, size, side: float, top: float, bottom: float,
              subject: str = "Booking itinerary") -> SimpleDocTemplate:
    name = _brand_name(doc)
    return SimpleDocTemplate(buffer, pagesize=size, leftMargin=side, rightMargin=side, topMargin=top, bottomMargin=bottom,
                             title=f"{name} {doc.reference}".strip(), author=name, subject=subject, creator=name)


def render(doc: base.Itinerary, now: datetime, story=_story, subject: str = "Booking itinerary") -> bytes:
    """The A4 PDF, the footer pinned to the bottom of every page with 'Page 1 of N'."""
    page_w, _ = A4
    width = page_w - 2 * A4_SIDE - 12  # the frame's own 6pt padding on each side
    footer = _p(_footer_line(doc), size=9, color=MUTED, leading=12)
    _, footer_h = footer.wrap(width - 70, 200)

    class Numbered(pdfcanvas.Canvas):
        """Holds the pages back until the last one, so each footer can say how many there are."""

        def __init__(self, *args, **kwargs):
            super().__init__(*args, **kwargs)
            self._pages: list[dict] = []

        def showPage(self):
            self._pages.append(dict(self.__dict__))
            self._startPage()

        def save(self):
            for number, state in enumerate(self._pages, start=1):
                self.__dict__.update(state)
                self.setStrokeColor(BORDER)
                self.setLineWidth(0.8)
                line = A4_TOP + footer_h + 10
                self.line(A4_SIDE + 6, line, page_w - A4_SIDE - 6, line)
                footer.drawOn(self, A4_SIDE + 6, A4_TOP)
                self.setFillColor(MUTED)
                self.setFont(base._fonts()[0], 9)
                self.drawRightString(page_w - A4_SIDE - 6, A4_TOP + footer_h - 9, f"Page {number} of {len(self._pages)}")
                super().showPage()
            super().save()

    buffer = io.BytesIO()
    _document(buffer, doc, A4, A4_SIDE, A4_TOP, A4_TOP + footer_h + 20, subject).build(story(doc, now, width), canvasmaker=Numbered)
    return buffer.getvalue()


def render_png(doc: base.Itinerary, now: datetime, story=_story) -> bytes:
    """The same design as one image on a narrow page, as tall as its content, so it reads on a phone."""
    width = PHONE_WIDTH - 2 * PHONE_SIDE - 12

    def page() -> list:
        return story(doc, now, width) + [Spacer(1, 15), HRFlowable(width="100%", thickness=0.8, color=BORDER, spaceAfter=8),
                                          _p(_footer_line(doc), size=9, color=MUTED, leading=12)]

    def height_of(flowable) -> float:
        if isinstance(flowable, KeepTogether):
            return sum(height_of(part) for part in flowable._content)
        return flowable.wrap(width, 100_000)[1] + flowable.getSpaceBefore() + flowable.getSpaceAfter()

    height = sum(height_of(flowable) for flowable in page()) + 2 * PHONE_SIDE + 14
    buffer = io.BytesIO()
    _document(buffer, doc, (PHONE_WIDTH, height), PHONE_SIDE, PHONE_SIDE, PHONE_SIDE).build(page())
    return base.to_png(buffer.getvalue(), dpi=round(PNG_PIXELS * 72 / PHONE_WIDTH))
