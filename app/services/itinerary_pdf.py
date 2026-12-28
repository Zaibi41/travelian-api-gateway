"""The booking's documents drawn with ReportLab: the data of an itinerary / e-ticket (admin, agency and website
downloads, Flights and Group Ticketing), the sale invoice, and the blocks the quotation and hotel voucher share.

The itinerary print itself (travelian#422) is laid out in app.services.itinerary_print; render() hands it over. An
agency's document (agency_contact set) carries only the agency's own logo, name and contact details, never Travelian's.

Times: flight times are local at each airport, as the supplier gave them. Booked, issued and hold-expiry times are
Pakistan time (PKT). Never shown: supplier names or logos, group ids, supplier cost, profit, other suppliers'
references. Airline logos from the website's one shared manifest (/airline-logos/index.json, app/services/airline_logos,
gateway#62), else the airline's IATA code as a badge. Fonts: DejaVu Sans, bundled (app/assets/fonts), which covers
Latin, Greek, Cyrillic and more; Arabic-script names (e.g. Urdu) print with their letters unjoined.
"""

from __future__ import annotations

import io
import json
import re
from dataclasses import dataclass, field
from datetime import datetime
from functools import lru_cache
from pathlib import Path
from zoneinfo import ZoneInfo

from app.core.titles import title_text
from app.services import baggage

from reportlab.lib import colors
from reportlab.lib.enums import TA_CENTER, TA_LEFT, TA_RIGHT
from reportlab.lib.pagesizes import A4
from reportlab.lib.styles import ParagraphStyle
from reportlab.lib.units import mm
from reportlab.pdfbase import pdfmetrics
from reportlab.pdfbase.ttfonts import TTFont
from reportlab.lib.utils import ImageReader
from reportlab.platypus import HRFlowable, Image, KeepTogether, Paragraph, SimpleDocTemplate, Spacer, Table, TableStyle

ASSETS = Path(__file__).resolve().parents[1] / "assets"
DATA = Path(__file__).resolve().parents[1] / "data"
PKT = ZoneInfo("Asia/Karachi")

# The Travelian print design (src/lib/ticket-invoice-pdf.ts).
NAVY, TEAL, TEXT, MUTED, LINE = (colors.HexColor(c) for c in ("#061f52", "#007d82", "#172b4d", "#52637c", "#cfd7e3"))
SOFT = colors.HexColor("#f3f6fa")
TRAVELIAN = {"name": "Travelian", "phone": "+92 324 4440014", "email": "info@travelian.pk", "website": "www.travelian.pk"}


def _travelian() -> dict[str, str]:
    """Website > Branding's phone and email when saved, else the PDF's built-in ones (read when a PDF is made)."""
    from app.services import site_contact

    value = site_contact.saved()
    return {**TRAVELIAN, "phone": value.phone, "email": value.email} if value else TRAVELIAN


FOOTER_SEPARATOR = "   ·   "


def footer_parts(agency_contact: list[str] | None) -> list[str]:
    """What the footer bar prints: Travelian's phone, email and website; or, on an agency's own document, only the contact
    details that agency has filled in (none at all: nothing, never Travelian's)."""
    if agency_contact is not None:
        return [part for part in agency_contact if part]
    contact = _travelian()
    return [contact["phone"], contact["email"], TRAVELIAN["website"]]


def draw_footer_line(canvas, font: str, page_w: float, parts: list[str]) -> None:
    """The footer bar's contact line, centred; the font shrinks (then the text is cut with an ellipsis) so a long website fits the bar."""
    from reportlab.pdfbase.pdfmetrics import stringWidth

    line = FOOTER_SEPARATOR.join(parts)
    if not line:
        return
    room, size = page_w - 24 * mm, 8.5
    while size > 6 and stringWidth(line, font, size) > room:
        size -= 0.5
    while len(line) > 1 and stringWidth(line, font, size) > room:
        line = line[:-2].rstrip() + "…"
    canvas.setFont(font, size)
    canvas.drawCentredString(page_w / 2, 10.5 * mm, line)


#: Airline code -> name, for flights whose data has only the code. Logos come from the website's shared manifest
#: (app/services/airline_logos, gateway#62); the gateway keeps no logo copies.
AIRLINES = {
    "9P": "Fly Jinnah", "OV": "Salam Air", "PA": "Airblue", "PK": "PIA", "PF": "AirSial", "G9": "Air Arabia", "EK": "Emirates",
    "EY": "Etihad", "FZ": "flydubai", "XY": "flynas", "F3": "flyadeal", "J9": "Jazeera Airways", "KU": "Kuwait Airways",
    "WY": "Oman Air", "PC": "Pegasus", "QR": "Qatar Airways", "SV": "Saudia", "UL": "SriLankan Airlines", "TK": "Turkish Airlines",
    "J2": "Azerbaijan Airlines", "CA": "Air China", "GF": "Gulf Air", "Z8": "Southair", "BA": "British Airways", "C6": "Centrum Air",
}
TYPE_LABEL = {"ADT": "Adult", "CHD": "Child", "INF": "Infant"}


# ---------- fonts and styles ----------

@lru_cache(maxsize=1)
def _fonts() -> tuple[str, str]:
    regular, bold = ASSETS / "fonts" / "DejaVuSans.ttf", ASSETS / "fonts" / "DejaVuSans-Bold.ttf"
    if regular.exists() and bold.exists():
        pdfmetrics.registerFont(TTFont("TravelianSans", str(regular)))
        pdfmetrics.registerFont(TTFont("TravelianSans-Bold", str(bold)))
        return "TravelianSans", "TravelianSans-Bold"
    return "Helvetica", "Helvetica-Bold"  # fallback: Latin only


def _p(text: str, size: float = 9, bold: bool = False, color=TEXT, align=TA_LEFT, leading: float | None = None) -> Paragraph:
    regular, heavy = _fonts()
    style = ParagraphStyle("p", fontName=heavy if bold else regular, fontSize=size, leading=leading or size * 1.3, textColor=color, alignment=align)
    return Paragraph((text or "").replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;"), style)


def _label(text: str) -> Paragraph:
    return _p(text.upper(), size=7.5, bold=True, color=TEAL)


def _line(label: str, value: str) -> Paragraph:
    """'BAGGAGE  10+20 kg' on one line: a teal label, then the value."""
    regular, heavy = _fonts()
    escape = lambda text: text.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")  # noqa: E731
    style = ParagraphStyle("line", fontName=regular, fontSize=8.5, leading=11.5, textColor=TEXT)
    return Paragraph(f'<font name="{heavy}" size="7.5" color="#007d82">{escape(label.upper())}</font>&nbsp;&nbsp;{escape(value)}', style)


# ---------- formatting ----------

@lru_cache(maxsize=1)
def _cities() -> dict[str, str]:
    try:
        return json.loads((DATA / "airport_cities.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}


def city(code: str | None) -> str:
    return _cities().get((code or "").upper(), "") if code else ""


def money(minor: int | None, currency: str | None) -> str:
    if minor is None:
        return "-"
    prefix = "Rs" if (currency or "PKR") == "PKR" else currency
    return f"{prefix} {minor / 100:,.0f}" if minor % 100 == 0 else f"{prefix} {minor / 100:,.2f}"


def pkt(value: datetime | None) -> str:
    """'15 Nov 2026, 02:56 PKT'."""
    return f"{value.astimezone(PKT):%d %b %Y, %H:%M} PKT" if value else "-"


def _local(value: str | None) -> tuple[str, str]:
    """('Wednesday, 18 Nov 2026', '03:25') from '2026-11-18T03:25' (local time at the airport)."""
    if not value:
        return "", ""
    try:
        moment = datetime.fromisoformat(value)
    except ValueError:
        return value, ""
    return f"{moment:%A}, {moment.day} {moment:%b %Y}", (f"{moment:%H:%M}" if "T" in value else "")


def meal(value) -> str:
    text = str(value).strip() if value is not None else ""
    folded = text.casefold()
    if folded in ("1", "yes", "true", "y"):
        return "Meal included"
    if folded in ("0", "no", "false", "n"):
        return "No meal"
    return text or "Meal info not available"


def airline_of(segment: dict) -> tuple[str | None, str, str | None]:
    """(airline code, airline name, flight number shown as 'OV 522'). The code appears once: in the flight number."""
    number = re.sub(r"[\s-]", "", str(segment.get("flight_number") or "")).upper()
    code = (segment.get("airline_code") or (number[:2] if len(number) > 2 else "") or "").upper() or None
    known = AIRLINES.get(code or "")
    name = (segment.get("airline_name") or "").strip()
    if not name or name.upper() == code:
        name = known or name
    shown = f"{number[:2]} {number[2:]}" if code and number.startswith(code) and len(number) > 2 else (number or None)
    return code, name, shown


def _image(path: Path, height: float, align: str = "LEFT") -> Image:
    """An image at `height`, its width from its own proportions (set at creation: ReportLab sizes lazy images itself)."""
    width_px, height_px = ImageReader(str(path)).getSize()
    image = Image(str(path), width=height * width_px / height_px, height=height)
    image.hAlign = align
    return image


def _agency_logo(data: bytes, height: float, max_width: float = 60 * mm):
    """The agency's own logo at `height` (narrower if it is very wide); None when the bytes can't be read as an image."""
    try:
        width_px, height_px = ImageReader(io.BytesIO(data)).getSize()
        width = height * width_px / height_px
        if width > max_width:
            width, height = max_width, max_width * height_px / width_px
        image = Image(io.BytesIO(data), width=width, height=height)
    except Exception:  # noqa: BLE001 - a bad logo never stops a ticket: the agency's name stands in for it
        return None
    image.hAlign = "LEFT"
    return image


def brand_for_agency(document: "Itinerary", agency_id: str) -> None:
    """Make this the agency's own document: its name, its logo, and only the contact details it has filled in."""
    from app.db import agencies, agency_logos

    document.agency_name = agency_logos.agency_name(agency_id) or ""
    logo = agency_logos.get(agency_id)
    document.logo = logo[1] if logo is not None else None
    document.agency_contact = agencies.footer_contact(agency_id)


def _airline_logo(code: str | None, name: str | None, height: float):
    """The airline's logo from the website's shared manifest (gateway#62), else its IATA code as a badge, never an empty
    box; None only when neither the logo nor the code is known (the airline name is printed beside it anyway)."""
    from app.services import airline_logos

    code, data = airline_logos.logo_for(code, name)
    if data:
        try:
            reader = ImageReader(io.BytesIO(data))
            width_px, height_px = reader.getSize()
            image = Image(io.BytesIO(data), width=min(height * width_px / height_px, 3.2 * height), height=height)
            image.hAlign = "LEFT"
            return image
        except Exception:  # noqa: BLE001 - an unreadable image: the badge instead
            pass
    return _code_badge(code, height) if code else None


def _code_badge(code: str, height: float) -> Table:
    """The airline's IATA code in a small rounded navy-outlined box, the same height as a logo."""
    badge = Table([[_p(code, size=max(7.5, height / mm * 1.15), bold=True, color=NAVY, align=TA_CENTER)]],
                  colWidths=[max(height * 1.4, 10 * mm)], rowHeights=[height])
    badge.setStyle(TableStyle([
        ("BACKGROUND", (0, 0), (-1, -1), SOFT), ("BOX", (0, 0), (-1, -1), 0.8, NAVY), ("ROUNDEDCORNERS", [3, 3, 3, 3]),
        ("ALIGN", (0, 0), (-1, -1), "CENTER"), ("VALIGN", (0, 0), (-1, -1), "MIDDLE"),
        ("LEFTPADDING", (0, 0), (-1, -1), 3), ("RIGHTPADDING", (0, 0), (-1, -1), 3), ("TOPPADDING", (0, 0), (-1, -1), 0), ("BOTTOMPADDING", (0, 0), (-1, -1), 0),
    ]))
    badge.hAlign = "LEFT"
    return badge


# ---------- the document ----------

@dataclass
class Traveler:
    passenger_type: str
    title: str | None
    first_name: str
    last_name: str
    passport: str | None = None
    fare_minor: int | None = None
    ticket_number: str | None = None


@dataclass
class Itinerary:
    reference: str
    product: str
    pnr: str | None
    booking_status: str
    issuance_status: str | None
    payment_status: str | None
    created_at: datetime | None
    hold_expires_at: datetime | None
    currency: str | None
    total_minor: int | None
    paid_minor: int | None
    travelers: list[Traveler] = field(default_factory=list)
    segments: list[dict] = field(default_factory=list)
    customer: str | None = None
    terms: list[str] = field(default_factory=list)  # only terms the booking actually carries; none are invented
    fare_note: str | None = None  # shown next to the fare, e.g. "Non-refundable · Non-changeable" (group bookings that carry it)
    show_fare: bool = True  # False (issue #18): a print without fare: no FARE column, no Total / Paid / Due
    card_fee_minor: int = 0  # card fee paid on top of the fare (travelian#74); printed under Paid when not 0
    kind: str = "itinerary"  # "invoice": a sale invoice (no status banner; issued by `issuer`)
    issuer: str | None = None  # the agency that issues an invoice
    logo: bytes | None = None  # an agency's own logo (PNG or JPEG) printed in place of Travelian's; None: Travelian's
    #: An agency's own document (issue 373): its filled-in [phone, email, website] (possibly none) replace Travelian's contact details
    #: in the footer and the contact card. None: a Travelian document, printed with Travelian's details exactly as before.
    agency_contact: list[str] | None = None
    mark_not_ticketed: bool = False  # the website's and email's download of an unissued flight (travelian#540)
    agency_name: str | None = None  # an agency's own document: the name beside its logo, and "Booked by"
    #: (base fare, taxes and fees) in minor units, only when the booking kept the airline's split and it adds up to the total.
    fare_split: tuple[int, int] | None = None
    show_passport: bool = True  # False: no Passport column (the customer link page)

    @property
    def state(self) -> str:
        if self.booking_status == "ticket_issued" or self.issuance_status == "issued":
            return "issued"
        if self.booking_status in ("cancelled", "expired", "hold_unrecorded"):
            return "closed"
        if self.payment_status == "paid" or (self.total_minor and (self.paid_minor or 0) >= self.total_minor):
            return "paid"
        return "hold"


def _card(rows, widths, extra=()) -> Table:
    table = Table(rows, colWidths=widths)
    table.setStyle(TableStyle([("BOX", (0, 0), (-1, -1), 0.8, LINE), ("ROUNDEDCORNERS", [6, 6, 6, 6]), ("VALIGN", (0, 0), (-1, -1), "TOP"),
                               ("LEFTPADDING", (0, 0), (-1, -1), 8), ("RIGHTPADDING", (0, 0), (-1, -1), 8),
                               ("TOPPADDING", (0, 0), (-1, -1), 6), ("BOTTOMPADDING", (0, 0), (-1, -1), 6), *extra]))
    return table


def _section(title: str, width: float) -> KeepTogether:
    return KeepTogether([Spacer(1, 3 * mm), _p(title.upper(), size=10.5, bold=True, color=NAVY),
                         HRFlowable(width="100%", thickness=0.6, color=NAVY, spaceBefore=1, spaceAfter=4)])


def _header(doc: Itinerary, width: float) -> Table:
    logo = _agency_logo(doc.logo, 15 * mm) if doc.logo else None
    if logo is None:  # an agency's document never borrows Travelian's logo (travelian#422): its name stands in
        logo = (_p(doc.agency_name or "", size=14, bold=True, color=NAVY) if doc.agency_contact is not None
                else _image(ASSETS / "travelian-logo.png", 15 * mm))
    title = "SALE INVOICE" if doc.kind == "invoice" else ("E-TICKET & ITINERARY" if doc.state == "issued" else "BOOKING ITINERARY")
    right = [_p(title, size=13, bold=True, color=NAVY, align=TA_RIGHT), Spacer(1, 2),
             _p(f"{'Invoice for booking' if doc.kind == 'invoice' else 'Booking reference'}  {doc.reference}", size=9.5, bold=True, align=TA_RIGHT)]
    if doc.pnr:
        right.append(_p(f"PNR  {doc.pnr}", size=12, bold=True, color=TEAL, align=TA_RIGHT))
    table = Table([[logo, right]], colWidths=[width * 0.5, width * 0.5])
    table.setStyle(TableStyle([("VALIGN", (0, 0), (-1, -1), "MIDDLE"), ("LINEBELOW", (0, 0), (-1, 0), 1.2, NAVY),
                               ("LEFTPADDING", (0, 0), (-1, -1), 0), ("RIGHTPADDING", (0, 0), (-1, -1), 0), ("BOTTOMPADDING", (0, 0), (-1, -1), 8)]))
    return table


def _issued_by(doc: Itinerary, width: float) -> Table:
    """A sale invoice: who issues it (the agency), the date and the customer; the booking is Travelian's."""
    left = [_p(doc.issuer or doc.agency_name or ("" if doc.agency_contact is not None else TRAVELIAN["name"]), size=10, bold=True, color=NAVY),
            _line("Invoice date", pkt(doc.created_at))]
    if doc.customer:
        left.append(_line("Customer", doc.customer))
    if doc.agency_contact is None:
        right = [_p("Booked through Travelian", size=10, bold=True, color=NAVY), _p(f"{_travelian()['email']}  ·  {TRAVELIAN['website']}", size=9)]
    else:  # an agency's invoice never names Travelian or prints its details
        right = [_p(part, size=9) for part in doc.agency_contact] or [_p(" ", size=9)]
    return _card([[left, right]], [width / 2, width / 2], [("LINEAFTER", (0, 0), (0, 0), 0.6, LINE)])


def _travelers(doc: Itinerary, width: float) -> Table:
    issued = doc.state == "issued"
    head = ["SR", "NAME", "TYPE", "PASSPORT"] + (["TICKET NO."] if issued else []) + (["FARE"] if doc.show_fare else [])
    count = len(head)
    rows = [[_p(h, size=7.5, bold=True, color=colors.white, align=TA_RIGHT if h == "FARE" else TA_LEFT) for h in head]]
    for index, traveler in enumerate(doc.travelers, start=1):
        name = " ".join(part for part in (title_text(traveler.title), traveler.first_name, traveler.last_name) if part)
        row = [_p(str(index)), _p(name, bold=True, color=NAVY), _p(TYPE_LABEL.get(traveler.passenger_type, traveler.passenger_type)),
               _p(traveler.passport or "-")]
        if issued:
            row.append(_p(traveler.ticket_number or "-"))
        if doc.show_fare:
            row.append(_p(money(traveler.fare_minor, doc.currency), align=TA_RIGHT))
        rows.append(row)
    if not doc.travelers:
        rows.append([_p(""), _p("Travelers not recorded", color=MUTED)] + [_p("")] * (count - 2))
    last_traveler = len(rows) - 1
    paid = doc.paid_minor or 0
    totals = (("Total", money(doc.total_minor, doc.currency), True), ("Paid", money(paid, doc.currency), False),
              *((("Card fee paid", money(doc.card_fee_minor, doc.currency), False),) if doc.card_fee_minor else ()),
              ("Due", money(max((doc.total_minor or 0) - paid, 0), doc.currency), True)) if doc.show_fare else ()
    for label, value, strong in totals:
        rows.append([""] * (count - 2) + [_p(label, bold=strong, align=TA_RIGHT), _p(value, size=10 if strong else 9, bold=strong, color=NAVY, align=TA_RIGHT)])
    shares = [0.05, 0.33, 0.09, 0.17] + ([0.19] if issued else []) + ([0.17] if doc.show_fare else [])
    table = Table(rows, colWidths=[width * share / sum(shares) for share in shares], repeatRows=1)
    table.setStyle(TableStyle([("BACKGROUND", (0, 0), (-1, 0), NAVY), ("ROWBACKGROUNDS", (0, 1), (-1, last_traveler), [colors.white, SOFT]),
                               ("BOX", (0, 0), (-1, last_traveler), 0.8, LINE), ("LINEABOVE", (count - 2, len(rows) - 1), (-1, len(rows) - 1), 0.8, NAVY),
                               ("VALIGN", (0, 0), (-1, -1), "MIDDLE"), ("TOPPADDING", (0, 0), (-1, -1), 4), ("BOTTOMPADDING", (0, 0), (-1, -1), 4)]))
    return table


def _leg(doc: Itinerary, segment: dict, width: float) -> KeepTogether:
    code, airline, flight = airline_of(segment)
    origin, destination = (segment.get("origin") or "").upper(), (segment.get("destination") or "").upper()
    leg = segment.get("leg")
    direction = f"Flight {leg}" if isinstance(leg, int) and leg > 0 else "Return" if segment.get("direction") == "return" else "Outbound"
    title = f"{direction}  ·  {city(origin) or origin}  to  {city(destination) or destination}"
    bar = Table([[_p(title, size=10.5, bold=True, color=colors.white)]], colWidths=[width])
    bar.setStyle(TableStyle([("BACKGROUND", (0, 0), (-1, -1), TEAL), ("LEFTPADDING", (0, 0), (-1, -1), 10),
                             ("TOPPADDING", (0, 0), (-1, -1), 4), ("BOTTOMPADDING", (0, 0), (-1, -1), 5), ("ROUNDEDCORNERS", [6, 6, 0, 0])]))

    def end(prefix: str, airport: str, when: str | None) -> list:
        day, clock = _local(when)
        cells = [_label("Departure" if prefix == "departure" else "Arrival")]
        if day:
            cells.append(_p(day, size=8.5))
        cells.append(_p(clock, size=18, bold=True, color=NAVY, leading=21) if clock else _p("Time not provided", size=8.5, color=MUTED))
        cells.append(_p(airport or "-", size=11.5, bold=True, color=NAVY))
        if city(airport):
            cells.append(_p(city(airport), size=8.5, color=MUTED))
        if segment.get(f"{prefix}_terminal"):
            cells.append(_p(f"Terminal {segment[f'{prefix}_terminal']}", size=8, color=MUTED))
        return cells

    status = None if doc.kind == "quotation" else {"issued": "Ticketed", "paid": "Confirmed, not ticketed", "hold": "On hold"}.get(doc.state) or doc.booking_status.replace("_", " ").capitalize()
    logo = _airline_logo(code, airline, 8 * mm)
    side = ([logo, Spacer(1, 2)] if logo else []) + [_p(airline or "Airline not recorded", size=9.5, bold=True, color=NAVY)]
    if flight:
        side.append(_p(f"Flight {flight}", size=9, bold=True, color=TEAL))
    for label, value in (("Cabin", segment.get("cabin")), ("Baggage", baggage.of_segment(segment).short()),
                         ("Meal", meal(segment.get("meal"))), ("Status", status)):
        if value:
            side.append(_line(label, str(value)))
    body = _card([[end("departure", origin, segment.get("departure_local")), _p("→", size=18, color=MUTED),
                   end("arrival", destination, segment.get("arrival_local")), side]],
                 [width * 0.31, width * 0.07, width * 0.31, width * 0.31],
                 [("LINEBEFORE", (3, 0), (3, 0), 0.6, LINE), ("VALIGN", (1, 0), (1, 0), "MIDDLE"), ("ROUNDEDCORNERS", [0, 0, 6, 6])])
    return KeepTogether([bar, body, Spacer(1, 3 * mm)])


def render(doc: Itinerary, now: datetime) -> bytes:
    """The PDF: the itinerary print (app.services.itinerary_print), or the sale invoice below."""
    if doc.kind != "invoice":
        from app.services import itinerary_print

        return itinerary_print.render(doc, now)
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
        canvas.setFillColor(colors.white)
        draw_footer_line(canvas, regular, page_w, footer_parts(doc.agency_contact))
        canvas.setFillColor(MUTED)
        canvas.setFont(regular, 7)
        canvas.drawString(margin, 19.5 * mm, f"Generated {pkt(now)}. Flight times are local at each airport.")
        canvas.drawRightString(page_w - margin, 19.5 * mm, f"Page {document.page}")
        canvas.restoreState()

    name = (doc.agency_name or doc.issuer or "") if doc.agency_contact is not None else TRAVELIAN["name"]
    template = SimpleDocTemplate(buffer, pagesize=A4, leftMargin=margin, rightMargin=margin, topMargin=margin, bottomMargin=26 * mm,
                                 title=f"{name} {doc.reference}".strip(), author=name, subject="Sale invoice", creator=name)
    story = [_header(doc, width), Spacer(1, 4 * mm), _section("Issued by", width), _issued_by(doc, width),
             _section("Travelers", width), _travelers(doc, width), Spacer(1, 2 * mm),
             _p("This is a sale invoice for the booking above. It does not include tax details.", size=8.5, color=MUTED)]
    if doc.fare_note:
        story += [Spacer(1, 1.5 * mm), _p(doc.fare_note, size=8.5, bold=True, color=NAVY, align=TA_RIGHT)]
    story.append(_section("Flights", width))
    if doc.segments:
        story += [_leg(doc, segment, width) for segment in doc.segments]
    else:
        story.append(_p("Flight details were not recorded for this booking.", color=MUTED))
    if doc.terms:
        story += [_section("Terms", width),
                  _card([[_p(f"{index}.", bold=True, color=TEAL), _p(term)] for index, term in enumerate(doc.terms, start=1)], [8 * mm, width - 8 * mm])]
    template.build(story, onFirstPage=frame, onLaterPages=frame)
    return buffer.getvalue()


def render_png(doc: Itinerary, now: datetime) -> bytes:
    """The itinerary as one image, laid out narrower than A4 so it reads on a phone."""
    from app.services import itinerary_print

    return itinerary_print.render_png(doc, now)


# ---------- PNG ----------

def to_png(pdf: bytes, dpi: int = 150) -> bytes:
    """The finished PDF as one PNG (so the two never differ): each page rendered at `dpi` (about 2x) on white, pages
    stacked top to bottom. PyMuPDF renders; Pillow stacks."""
    import pymupdf
    from PIL import Image as PILImage

    pages = []
    with pymupdf.open(stream=pdf, filetype="pdf") as document:
        for page in document:
            pixmap = page.get_pixmap(dpi=dpi, alpha=False)
            pages.append(PILImage.frombytes("RGB", (pixmap.width, pixmap.height), pixmap.samples))
    if not pages:
        raise ValueError("the PDF has no pages")
    width, height = max(page.width for page in pages), sum(page.height for page in pages)
    sheet = PILImage.new("RGB", (width, height), "white")
    top = 0
    for page in pages:
        sheet.paste(page, (0, top))
        top += page.height
    out = io.BytesIO()
    sheet.save(out, format="PNG", optimize=True)
    return out.getvalue()


def document_for(booking, people, *, pnr: str | None, show_fare: bool = True, ticket_numbers: bool = True) -> Itinerary:
    """The itinerary of a booking (app.db.bookings.BookingRow) and its people (app.db.booking_people), as the admin prints
    it. pnr: what the caller may show. ticket_numbers=False leaves them out (the website before the booking is issued)."""
    from app.services import group_terms

    travelers = []
    for traveler in (people.travelers if people else []):
        passport = traveler.document_number if traveler.id_type == "PSPT" else None
        travelers.append(Traveler(traveler.passenger_type, traveler.title, traveler.first_name, traveler.last_name,
                                  passport, traveler.selling_minor, traveler.ticket_number if ticket_numbers else None))
    customer = f"{people.customer.first_name} {people.customer.last_name}".strip() if people and people.customer else booking.customer_name
    paid = sum(payment.amount_minor for payment in people.payments) if people else 0
    document = Itinerary(
        reference=booking.booking_id, product=booking.product, pnr=pnr,
        booking_status=booking.status, issuance_status=booking.ticket_status, payment_status=booking.payment_status,
        created_at=booking.created_at, hold_expires_at=booking.hold_expires_at, currency=booking.currency, total_minor=booking.total_minor,
        paid_minor=paid, travelers=travelers, segments=[segment for segment in (booking.itinerary or []) if isinstance(segment, dict)],
        customer=customer, show_fare=show_fare, card_fee_minor=sum(getattr(payment, "card_fee_minor", 0) for payment in people.payments) if people else 0,
    )
    split = (booking.itinerary or [{}])[0]
    split = split.get("fare_split") if isinstance(split, dict) else None
    if isinstance(split, dict) and split.get("total_minor") == booking.total_minor and 0 < (split.get("base_minor") or 0) <= booking.total_minor:
        # Only while the selling price is still the one the split was made for.
        document.fare_split = (split["base_minor"], booking.total_minor - split["base_minor"])
    if group_terms.acknowledgement(getattr(people, "events", None)) is not None:
        # The booking carries the stored group fare terms: the tag next to the fare and the full line in the terms box.
        document.fare_note, document.terms = group_terms.TAG, [group_terms.TERM]
    return document
