"""What every document shares: the letterhead's values, money and dates, and the flight tables."""

from __future__ import annotations

from datetime import date, datetime

from app.documents.model import Brand, Cell, Column, Section
from app.documents.render import data_uri
from app.services import itinerary_pdf as base



def money(minor: int, currency: str | None) -> str:
    """'PKR 185,000' (paisa only when there are some)."""
    code = currency or "PKR"
    return f"{code} {minor / 100:,.0f}" if minor % 100 == 0 else f"{code} {minor / 100:,.2f}"


def day(value: date | datetime) -> str:
    return f"{value.day} {value:%b %Y}"


def long_day(value: date) -> str:
    return f"{value:%a}, {day(value)}"


def span(minutes) -> str:
    return f"{minutes // 60}h {minutes % 60:02d}m" if isinstance(minutes, int) and minutes > 0 else ""


def brand(agency_id: str | None, sender: dict | None = None) -> Brand:
    """The letterhead of the issuer: the agency's own name, logo, tagline and filled-in contacts (never Travelian's), or
    Travelian's. sender: the agency's details when the caller already has them (as app.db.quotations.sender gives)."""
    if not agency_id:
        from app.services import site_contact
        from app.services.email_templates import ADDRESS

        # Travelian's tagline and office address are what Website > Branding saved.
        saved = site_contact.saved()
        contacts = [*base.footer_parts(None), (saved.office_address if saved else None) or ADDRESS]
        logo = base.ASSETS / "travelian-logo.png"
        return Brand("Travelian", saved.tagline if saved else None, contacts, data_uri(logo.read_bytes()))
    from app.db import quotations as store

    sender = sender if sender is not None else store.sender(agency_id)
    found = store.logo_of_agency(agency_id) if sender.get("has_logo") else None
    contacts = [sender.get(key) for key in ("contact_phone", "contact_email", "website", "office_address")]
    return Brand(sender.get("agency_name") or "", sender.get("tagline") or None, [value for value in contacts if value],
                 data_uri(found[1]) if found else None)


def with_durations(segments: list[dict]) -> list[dict]:
    """A flight stored without a duration (a typed quotation, some bookings): worked out from its local times."""
    from app.services import pnr_converter

    found = []
    for segment in segments:
        minutes = None if segment.get("duration_minutes") else pnr_converter.flight_minutes(
            segment.get("origin"), segment.get("destination"), segment.get("departure_local"), segment.get("arrival_local"))
        found.append({**segment, "duration_minutes": minutes} if minutes else segment)
    return found


def airport_cell(code: str | None, when: str | None, terminal: str | None = None, split: bool = False) -> Cell:
    """'04:30 · Fri, 12 Mar 2027' over 'Lahore (LHE) · Allama Iqbal International Airport'."""
    from app.services import pnr_converter

    code = (code or "").upper()
    known = pnr_converter.airport(code) if code else None
    city = (known.city if known else None) or ""
    place = f"{city} ({code})" if city else code
    name = f"Terminal {terminal}" if terminal else ((known.airport if known else None) or "")
    clock = when_day = ""
    try:
        moment = datetime.fromisoformat(when or "")
        when_day = long_day(moment)
        clock = f"{moment:%H:%M}" if "T" in when else ""
    except ValueError:
        pass
    if split:  # city (code) on its own line, the airport under it
        return Cell(when_day, [name.removesuffix(" Airport")] if name else [], lead=clock, mid=place)
    sub = " · ".join(part for part in (place, name) if part)
    return Cell(when_day, [sub] if sub else [], lead=clock)


def airline_cell(segment: dict, name_first: bool = False) -> Cell:
    """The airline's logo (else its two letters), the flight number and the airline. With name_first a known airline
    name decides the logo, whatever code the flight number carries."""
    from app.services import airline_logos

    code, name, number = base.airline_of(segment)
    logo_code = (airline_logos.code_of(name) if name_first else None) or code
    found_code, data = airline_logos.logo_for(logo_code, name)
    logo = data_uri(data) if data else None
    badge = None if logo else (found_code or logo_code)
    if number:
        return Cell(number, [name] if name else [], strong=True, logo=logo, badge=badge)
    return Cell(name or "", strong=True, logo=logo, badge=badge)


def city_name(code: str | None) -> str:
    code = (code or "").upper()
    return base.city(code) or code


def hotel_section(lines: list[dict], currency: str | None, heading: str = "Accommodation") -> Section | None:
    """Priced hotel lines: amount = rooms x nights x rate per night."""
    from app.db.quotations import extra_amount, hotel_nights

    rows = []
    for line in lines:
        nights = hotel_nights(line)
        stay = f"{day(date.fromisoformat(str(line['check_in'])))} – {day(date.fromisoformat(str(line['check_out'])))}"
        rows.append([Cell(line["hotel"], [line["city"]] if line.get("city") else [], strong=True),
                     Cell(stay, [f"{nights} night{'' if nights == 1 else 's'}"]),
                     Cell(line.get("room_type") or "", [line["meal"]] if line.get("meal") else []), Cell(str(line["rooms"])),
                     Cell(money(line["rate_minor"], currency)), Cell(money(extra_amount(line), currency))])
    if not rows:
        return None
    return Section([Column("Hotel"), Column("Stay"), Column("Room / Meal"), Column("Rooms", "c"), Column("Rate / night", "r"),
                    Column("Amount", "r")], rows, heading).trimmed()


def flight_section(heading: str, rows: list[list[Cell]], last: str = "Class / Status") -> Section:
    return Section([Column("Flight"), Column("Departure"), Column("Arrival"), Column("Duration"), Column(last)],
                   rows, heading).trimmed()


def flight_sections(segments: list[dict], rows: list[list[Cell]], status_column: str = "Class / Status") -> list[Section]:
    """One table per direction (multi-city: per flight), headed 'Outbound · Lahore → Dubai · 3h 15m'."""
    groups: list[tuple[tuple, list[int]]] = []
    for index, segment in enumerate(segments):
        key = (segment.get("leg") or 0, segment.get("direction") or "outbound")
        if not groups or groups[-1][0] != key:
            groups.append((key, []))
        groups[-1][1].append(index)
    sections = []
    for (leg, direction), indexes in groups:
        first, last = segments[indexes[0]], segments[indexes[-1]]
        label = f"Flight {leg}" if leg else "Return" if direction == "return" else "Outbound"
        route = f"{city_name(first.get('origin'))} → {city_name(last.get('destination'))}"
        total = span(segments[indexes[0]].get("duration_minutes")) if len(indexes) == 1 else ""
        sections.append(flight_section(" · ".join(part for part in (label, route, total) if part), [rows[i] for i in indexes], status_column))
    return sections
