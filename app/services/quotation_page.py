"""The page of every quotation (image and PDF), laid out as the owner's sample: logo, title, clean boxes, one large price,
an Important Note and who prepared it, read at a glance on a phone. Umrah: three boxes side by side (travelers, package,
hotels). Flights: one box per flight. Never printed: supplier names, supplier cost, margin, the fare/markup split, internal
ids; an agency's page carries only the agency's own name, logo and contacts."""

from __future__ import annotations

from datetime import date, datetime

from reportlab.lib import colors
from reportlab.lib.enums import TA_CENTER
from reportlab.pdfbase.pdfmetrics import stringWidth
from reportlab.platypus import Flowable, Spacer, Table, TableStyle

from app.db.quotations import Quotation
from app.services import group_terms, itinerary_pdf as base, quotations
from app.services.quotations import ROOM_KINDS, is_group, is_manual, quoted_by

PAGE_INNER = 328  # quotation_image.INNER
GAP = 6
COLUMNS = (96, 111, PAGE_INNER - 96 - 111 - 2 * GAP)  # travelers, package, hotels
EXPIRED = colors.HexColor("#7f1d1d")


class Icon(Flowable):
    """A small flat icon, drawn here (no image files or icon fonts)."""

    def __init__(self, kind: str, size: float = 17, color=base.TEAL):
        super().__init__()
        self.kind, self.width, self.height, self.color = kind, size, size, color
        self.hAlign = "CENTER"

    def draw(self) -> None:
        c = self.canv
        c.saveState()
        c.scale(self.width / 20, self.height / 20)  # drawn on a 20 x 20 grid
        c.setFillColor(self.color)
        c.setStrokeColor(self.color)
        getattr(self, f"_{self.kind}")(c)
        c.restoreState()

    @staticmethod
    def _person(c, x=10.0, scale=1.0):
        c.circle(x, 10 + 5 * scale, 3.4 * scale, stroke=0, fill=1)
        c.roundRect(x - 5.5 * scale, 10 - 8 * scale, 11 * scale, 9.5 * scale, 4 * scale, stroke=0, fill=1)

    def _adult(self, c):
        self._person(c)

    def _people(self, c):
        self._person(c, 3.8, 0.6)
        self._person(c, 16.2, 0.6)
        self._person(c, 10, 0.95)

    def _child(self, c):
        self._person(c, 10, 0.75)

    def _infant(self, c):
        c.circle(10, 14.5, 3.6, stroke=0, fill=1)
        c.roundRect(5, 2, 10, 10.5, 5, stroke=0, fill=1)
        c.setStrokeColor(colors.white)
        c.setLineWidth(1.1)
        c.line(6, 10, 14, 4.5)

    def _kaaba(self, c):
        c.rect(3, 2, 14, 14, stroke=0, fill=1)
        c.setFillColor(colors.white)
        c.rect(3, 11.5, 14, 1.6, stroke=0, fill=1)
        c.rect(8.3, 2, 3.4, 6, stroke=0, fill=1)

    def _mosque(self, c):
        c.rect(6, 2, 12, 7, stroke=0, fill=1)
        c.wedge(7, 4, 17, 14, 0, 180, stroke=0, fill=1)
        c.rect(11.6, 13.5, 0.8, 3, stroke=0, fill=1)
        c.rect(2, 2, 2.4, 13, stroke=0, fill=1)
        c.circle(3.2, 16.5, 1.7, stroke=0, fill=1)
        c.setFillColor(colors.white)
        c.roundRect(10.3, 2, 3.4, 4.5, 1.7, stroke=0, fill=1)

    def _car(self, c):
        c.roundRect(5, 9, 10, 7, 3, stroke=0, fill=1)
        c.roundRect(2, 5, 16, 7, 2.5, stroke=0, fill=1)
        c.rect(4, 2.5, 3, 3, stroke=0, fill=1)
        c.rect(13, 2.5, 3, 3, stroke=0, fill=1)
        c.setFillColor(colors.white)
        c.roundRect(6.3, 11.2, 7.4, 3.4, 1.2, stroke=0, fill=1)
        c.circle(5.2, 8.3, 1.2, stroke=0, fill=1)
        c.circle(14.8, 8.3, 1.2, stroke=0, fill=1)

    def _bus(self, c):
        c.roundRect(3, 4, 14, 14, 2.5, stroke=0, fill=1)
        c.rect(5, 2, 3, 3, stroke=0, fill=1)
        c.rect(12, 2, 3, 3, stroke=0, fill=1)
        c.setFillColor(colors.white)
        c.rect(5, 10.5, 10, 5, stroke=0, fill=1)
        c.circle(6, 7.2, 1.2, stroke=0, fill=1)
        c.circle(14, 7.2, 1.2, stroke=0, fill=1)

    def _ticket(self, c):
        self._plane(c)

    def _plane(self, c):
        path = c.beginPath()
        points = [(19, 10), (17, 11.3), (12, 11.3), (8, 18), (6, 18), (8, 11.3), (4, 11.3), (2.3, 13.5), (1, 13.5), (2, 10),
                  (1, 6.5), (2.3, 6.5), (4, 8.7), (8, 8.7), (6, 2), (8, 2), (12, 8.7), (17, 8.7)]
        path.moveTo(*points[0])
        for point in points[1:]:
            path.lineTo(*point)
        path.close()
        c.drawPath(path, stroke=0, fill=1)

    def _clock(self, c):
        c.circle(10, 10, 8.5, stroke=0, fill=1)
        c.setStrokeColor(colors.white)
        c.setLineWidth(1.6)
        c.line(10, 10, 10, 15)
        c.line(10, 10, 14, 10)

    def _bag(self, c):
        c.roundRect(3, 3, 14, 11, 2, stroke=0, fill=1)
        c.setLineWidth(1.6)
        c.roundRect(7, 13, 6, 4.5, 1.5, stroke=1, fill=0)

    def _calendar(self, c):
        c.roundRect(2, 2, 16, 15, 2, stroke=0, fill=1)
        c.rect(5, 15, 2, 4, stroke=0, fill=1)
        c.rect(13, 15, 2, 4, stroke=0, fill=1)
        c.setFillColor(colors.white)
        c.rect(4, 4, 12, 8, stroke=0, fill=1)
        c.setFillColor(self.color)
        for x in (5.5, 9, 12.5):
            for y in (5.3, 8.7):
                c.rect(x, y, 2, 2, stroke=0, fill=1)

    def _visa(self, c):
        c.roundRect(4, 2, 12, 16, 1.5, stroke=0, fill=1)
        c.setStrokeColor(colors.white)
        c.setLineWidth(1)
        c.circle(10, 11.5, 3.2, stroke=1, fill=0)
        c.line(7, 5.5, 13, 5.5)


class Rule(Flowable):
    """A centred line with a plane or a text in its middle."""

    def __init__(self, width: float, text: str | None = None, size: float = 11.5):
        super().__init__()
        self.width, self.text, self.size, self.height = width, text, size, size * 1.5

    def draw(self) -> None:
        c, middle, y = self.canv, self.width / 2, self.height / 2
        regular, _ = base._fonts()
        half = stringWidth(self.text, regular, self.size) / 2 + 9 if self.text else 14
        c.saveState()
        c.setStrokeColor(base.TEAL)
        c.setFillColor(base.TEAL)
        c.setLineWidth(1)
        if half + 24 < middle:  # a long package name leaves no room for lines
            for left, right in ((12, middle - half), (middle + half, self.width - 12)):
                c.line(left, y, right, y)
            c.circle(12, y, 2, stroke=0, fill=1)
            c.circle(self.width - 12, y, 2, stroke=0, fill=1)
        if self.text:
            c.setFont(regular, self.size)
            c.drawCentredString(middle, y - self.size * 0.34, self.text)
        else:
            c.translate(middle - 8, y - 8)
            c.scale(0.8, 0.8)
            Icon._plane(None, c)
        c.restoreState()


def _p(text: str, size: float = 9.5, bold: bool = False, color=base.TEXT, center: bool = False):
    return base._p(text, size=size, bold=bold, color=color, leading=size * 1.35, **({"align": TA_CENTER} if center else {}))


def _rows(width: float, rows: list[tuple[str, list]]) -> Table:
    """Icon beside its lines, a thin line between rows."""
    if not rows:
        return ""
    table = Table([[Icon(kind, 14), lines] for kind, lines in rows], colWidths=[16, width - 16])
    table.setStyle(TableStyle([("VALIGN", (0, 0), (-1, -1), "MIDDLE"), ("LEFTPADDING", (0, 0), (-1, -1), 0),
                               ("RIGHTPADDING", (0, 0), (-1, -1), 0), ("LEFTPADDING", (1, 0), (1, -1), 3),
                               ("TOPPADDING", (0, 0), (-1, -1), 5), ("BOTTOMPADDING", (0, 0), (-1, -1), 5),
                               ("LINEBELOW", (0, 0), (-1, -2), 0.6, base.LINE, None, (1, 2))]))
    return table


def _fact(label: str, value: str) -> list:
    return [_p(label, 8, color=base.MUTED), _p(value, 9.5, True, base.NAVY)]


def _travelers(quotation: Quotation) -> list:
    counts = {line["kind"]: line["count"] for line in quotation.price_lines}
    adults = counts.get("adult", 0) + sum(counts.get(kind, 0) for kind in ROOM_KINDS)
    children, infants = counts.get("child", 0), counts.get("infant", 0)
    rows = [("people", _fact("Total Members", str(adults + children + infants))), ("adult", _fact("Adults", str(adults)))]
    if children:
        rows.append(("child", _fact("Children", str(children))))
    if infants:
        rows.append(("infant", _fact("Infants", str(infants))))
    return rows


def _stays(package: dict) -> list:
    """The nights in each city, for the hotels whose dates were added."""
    rows = []
    for key, icon, city in (("makkah", "kaaba", "Makkah"), ("madinah", "mosque", "Madinah")):
        stay = quotations.nights(package[key])
        if stay is not None:
            rows.append((icon, _fact(f"{city} Stay", f"{stay} Night{'' if stay == 1 else 's'}")))
    return rows


def _package(quotation: Quotation) -> list:
    package = quotation.package
    ticks, note = package["inclusions"], package.get("transport_note")
    rows = _stays(package)
    if note or ticks.get("transport"):
        rows.append(("car", _fact("Transport", note or "Included")))
    if ticks.get("ziyarat"):
        rows.append(("bus", _fact("Ziyarat", "Included")))
    if ticks.get("visa"):
        rows.append(("visa", _fact("Visa", "Included")))
    if ticks.get("ticket"):
        rows.append(("ticket", _fact("Air Ticket", "Included")))
    elif not quotation.itinerary:
        rows.append(("ticket", _fact("Air Ticket", "Not included")))
    return rows


def _hotels(quotation: Quotation) -> list:
    rows = []
    for key, city, icon, place in (("makkah", "Makkah", "kaaba", "the Haram"), ("madinah", "Madinah", "mosque", "Masjid an-Nabawi")):
        hotel = quotation.package[key]
        lines = _fact(f"{city} Hotel", hotel["name"])
        if hotel.get("distance_m") is not None:
            lines.append(_p(f"{hotel['distance_m']:,} m to {place}", 8))
        if quotations.nights(hotel) is not None:
            stay = " to ".join(f"{day.day} {day:%b}" for day in (date.fromisoformat(hotel[end]) for end in ("check_in", "check_out")))
            lines.append(_p(stay, 8))
        if hotel.get("meals"):
            lines.append(_p(f"Meals: {hotel['meals']}", 8, color=base.MUTED))
        rows.append((icon, lines))
    return rows


def _boxes(quotation: Quotation) -> Table:
    """The three boxes side by side, all as tall as the tallest."""
    columns = [("people", "Traveler Details", _travelers(quotation)), ("calendar", "Package Details", _package(quotation)),
               ("mosque", "Hotel Details", _hotels(quotation))]
    heads, bodies = [], []
    for (icon, title, rows), width in zip(columns, COLUMNS):
        heads.append([Icon(icon, 15, colors.white), Spacer(1, 2), _p(title, 8.6, True, colors.white, center=True)])
        bodies.append(_rows(width - 8, rows))
    table = Table([[heads[0], "", heads[1], "", heads[2]], [bodies[0], "", bodies[1], "", bodies[2]]],
                  colWidths=[COLUMNS[0], GAP, COLUMNS[1], GAP, COLUMNS[2]])
    style = [("VALIGN", (0, 0), (-1, -1), "TOP"), ("ALIGN", (0, 0), (-1, 0), "CENTER"), ("LEFTPADDING", (0, 0), (-1, -1), 4),
             ("RIGHTPADDING", (0, 0), (-1, -1), 4), ("TOPPADDING", (0, 0), (-1, -1), 4), ("BOTTOMPADDING", (0, 0), (-1, -1), 4)]
    for column in (0, 2, 4):
        style += [("BACKGROUND", (column, 0), (column, 0), base.NAVY), ("BOX", (column, 0), (column, 1), 0.9, base.NAVY)]
    table.setStyle(TableStyle(style))
    return table


def _titled(title: str, body: list, body_color=None) -> Table:
    """A full-width box with a navy title bar."""
    table = Table([[_p(title, 11.5, True, colors.white)], [body]], colWidths=[PAGE_INNER])
    style = [("BACKGROUND", (0, 0), (0, 0), base.NAVY), ("BOX", (0, 0), (-1, -1), 0.9, base.NAVY),
             ("LEFTPADDING", (0, 0), (-1, -1), 12), ("RIGHTPADDING", (0, 0), (-1, -1), 12),
             ("TOPPADDING", (0, 0), (-1, -1), 6), ("BOTTOMPADDING", (0, 0), (-1, -1), 8)]
    if body_color:
        style.append(("BACKGROUND", (0, 1), (0, 1), body_color))
    table.setStyle(TableStyle(style))
    return table


def _band(title: str, amount: str, above: list[str] = (), below: list[str] = (), small: list[str] = ()) -> Table:
    """The one large price."""
    _, heavy = base._fonts()
    size = min(34.0, 34.0 * (PAGE_INNER - 30) / stringWidth(amount, heavy, 34))
    body = [*(_p(line, 9.5, color=colors.white, center=True) for line in above), _p(amount, size, True, colors.white, center=True),
            *(_p(line, 10, True, colors.white, center=True) for line in below)]
    if small:
        body += [Spacer(1, 3), *(_p(line, 9, color=colors.white, center=True) for line in small)]
    return _titled(title, body, base.TEAL)


def _head(quotation: Quotation, at: datetime, logo, named: bool, title: str) -> list:
    """Logo (or the agency's name in words), the agency's name under its logo, the title."""
    if not named:
        # Centred by a table: the page is drawn flowable by flowable from the left margin.
        logo = Table([[logo]], colWidths=[PAGE_INNER])
        logo.setStyle(TableStyle([("ALIGN", (0, 0), (-1, -1), "CENTER"), ("BOTTOMPADDING", (0, 0), (-1, -1), 0)]))
    page = [_p(quoted_by(quotation), 22, True, base.NAVY, center=True) if named else logo]
    if quotation.agency_id and not named:
        page.append(_p(quoted_by(quotation), 12, True, base.NAVY, center=True))
    return page + [Spacer(1, 6), _p(title, 20, True, base.NAVY, center=True)]


def _customer(quotation: Quotation) -> list:
    line = quotations.customer_line(quotation)
    return [_p(line, 9, True, base.NAVY, center=True)] if line else []


def _expired(quotation: Quotation, at: datetime) -> list:
    if quotation.status(at) != "expired":
        return []
    return [Spacer(1, 4), _p("This quotation has expired. Ask for a new one.", 11, True, EXPIRED, center=True)]


def _end(quotation: Quotation, notes: list) -> list:
    """The Important Note (when there is something to say) and who prepared the quotation."""
    note = [Spacer(1, 8), _titled("Important Note", notes)] if notes else []
    return note + [Spacer(1, 6), Rule(PAGE_INNER, size=11), _p(f"Prepared by {quoted_by(quotation)}", 10, True, base.NAVY, center=True)]


def _extras(quotation: Quotation) -> list:
    lines = []
    for title, *rest in quotations.extra_blocks(quotation):
        lines += [_p(title, 9.5, True, base.NAVY), _p(" · ".join(rest), 8.5), Spacer(1, 3)]
    return [Spacer(1, 8), _titled("Additional Services", lines[:-1])] if lines else []


def _manual_notes(quotation: Quotation) -> list:
    return [*(_p(line, 9.5) for line in quotations.manual_footer(quotation)),
            *(_p(line, 8.5, color=base.MUTED) for line in (quotation.quote_terms or "").splitlines() if line.strip())]


def _manual_total(quotation: Quotation) -> Table:
    above, _, below = quotations.total_lines(quotation)
    above = [*above, "Total:"] if above else above  # with a discount: subtotal, discount, then the total
    return _band("Estimated Total Cost", base.money(quotation.total_minor, quotation.currency), above, below,
                 ["Price per person", "   |   ".join(quotations.manual_price_text(quotation))]
                 if quotations.added(quotation, "show_per_person") else [])


#: Which icon goes with each line of a flight (quotations.flight_lines).
_FLIGHT_ICONS = {"airline": "plane", "date": "calendar", "times": "clock", "stops": "bus", "baggage": "bag"}


def _flight(flight: dict, group: bool) -> Table:
    """One flight: the route as its title, its details in two columns."""
    lines = dict(quotations.flight_lines(flight, group))
    widths = ((PAGE_INNER - 24) * 0.58, (PAGE_INNER - 24) * 0.42)  # departs and arrives stay on one line
    columns = []
    for kinds, width in zip((("airline", "date", "times"), ("stops", "baggage")), widths):
        rows = [(_FLIGHT_ICONS[kind], [_p(lines[kind], 9.5, kind in ("airline", "times"), base.NAVY if kind in ("airline", "times") else base.TEXT)])
                for kind in kinds if kind in lines]
        columns.append(_rows(width - 4, rows) if rows else "")
    body = Table([columns], colWidths=list(widths))
    body.setStyle(TableStyle([("VALIGN", (0, 0), (-1, -1), "TOP"), ("LEFTPADDING", (0, 0), (-1, -1), 0),
                              ("RIGHTPADDING", (0, 0), (-1, -1), 4)]))
    return _titled(lines.get("route", "Flight"), [body])


def story(quotation: Quotation, at: datetime, logo, named: bool) -> list:
    """The page of any quotation."""
    if quotation.package:
        return _umrah(quotation, at, logo, named)
    page = _head(quotation, at, logo, named, "Flight Price Estimation")
    manual, group = is_manual(quotation), is_group(quotation)
    if manual:
        page += _customer(quotation)
        if quotations.contact_line(quotation):
            page.append(_p(quotations.contact_line(quotation), 8.5, center=True))
    elif quotation.customer_name:
        page.append(_p(f"For {quotation.customer_name}", 10, True, base.NAVY, center=True))
    page += _expired(quotation, at)
    for flight in quotation.itinerary:
        page += [Spacer(1, 8), _flight(flight, group)]
    if manual:
        page += _extras(quotation) + [Spacer(1, 8), _manual_total(quotation)]
        return page + _end(quotation, _manual_notes(quotation))
    party = quotations.party_line(quotation)
    page += [Spacer(1, 8), _band("Total Price", base.money(quotation.total_minor, quotation.currency), small=[party] if party else [])]
    return page + _end(quotation, [_p(group_terms.TERM, 9.5)] if group else [])


def _umrah(quotation: Quotation, at: datetime, logo, named: bool) -> list:
    package = quotation.package
    page = _head(quotation, at, logo, named, "Umrah Price Estimation")
    page.append(Rule(PAGE_INNER, package["name"]) if stringWidth(package["name"], base._fonts()[0], 11.5) < PAGE_INNER - 20
                else _p(package["name"], 11.5, color=base.TEAL, center=True))
    city = package.get("departure_city")
    travel = " · ".join(part for part in (quotations.travel_dates(package), f"from {city}" if city else "") if part)
    page += [_p(travel, 8.5, color=base.MUTED, center=True)] if travel else []
    page += _customer(quotation)
    if quotations.contact_line(quotation):
        page.append(_p(quotations.contact_line(quotation), 8.5, center=True))
    page += _expired(quotation, at) + [Spacer(1, 8), _boxes(quotation)]
    if quotation.itinerary:
        flights = []
        for flight in quotation.itinerary:
            flights += [_p(" · ".join(text for _, text in quotations.flight_lines(flight, False)), 8.5), Spacer(1, 3)]
        page += [Spacer(1, 8), _titled("Flights", flights[:-1])]
    page += _extras(quotation) + [Spacer(1, 8), _manual_total(quotation)]
    return page + _end(quotation, _manual_notes(quotation))
