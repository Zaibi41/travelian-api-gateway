"""A quotation as a document: Umrah or flight, typed by hand, from a search or from a group fare. Never printed: supplier
names, supplier cost, margin, the fare/markup split or internal ids."""

from __future__ import annotations

from dataclasses import replace
from datetime import date, datetime

from app.db.quotations import Quotation, extra_amount
from app.documents import common, flight_quotation
from app.documents.common import money
from app.documents.model import Box, Cell, Column, Document, Section
from app.schemas.quotations import ROOM_KINDS
from app.services import baggage, group_terms, itinerary_pdf as base, quotations as service

_EXPIRED = "This quotation has expired. Ask for a new one."
#: Printed when the sender has no terms of their own (the owner's sample).
_STANDARD_TERMS = ("Fares and availability are subject to change until tickets are issued.",
                   "Hotel rates are per room per night unless stated otherwise.",
                   "Visa approval is at the sole discretion of the embassy; visa fees are non-refundable.",
                   "Cancellation and change penalties apply as per airline and hotel policy.")


def _stops(flight: dict, group: bool) -> str:
    cities = flight.get("stop_cities") or []
    stops = flight.get("stops")
    if stops is None:
        if group and not cities:
            return ""  # a group fare doesn't say: nothing is claimed
        stops = len(cities)
    if not stops:
        return ""  # a direct flight is just its duration
    return service.stops_line(flight, group)


def _flight_rows(quotation: Quotation) -> list[list[Cell]]:
    group, manual = service.is_group(quotation), service.is_manual(quotation)
    _, travelers = service.trip_of(quotation)
    cabin = "" if manual else service.trip_of(quotation)[0].cabin.replace("_", " ").capitalize()
    rows = []
    for flight in quotation.itinerary:
        fare = flight.get("fare_name") or ""
        main = cabin or fare
        bags = baggage.bags_text(flight["baggage"]) if flight.get("baggage") else ""
        extras = [flight.get("status") or "", fare if cabin else "", bags, base.meal(flight["meal"]) if flight.get("meal") else ""]
        duration = common.span(flight.get("duration_minutes"))
        stops = _stops(flight, group)
        rows.append([
            common.airline_cell(flight, name_first=True),  # the name typed, not the number's code
            common.airport_cell(flight.get("origin"), flight.get("departure_local"), split=True),
            common.airport_cell(flight.get("destination"), flight.get("arrival_local"), split=True),
            Cell(duration, [stops] if stops else []) if duration else Cell(stops),
            Cell(main, [part for part in extras if part]),
        ])
    return rows


def _passengers(count: int, one: str, many: str) -> str:
    return f"{count} {one if count == 1 else many}" if count else ""


def _party(quotation: Quotation) -> str:
    _, travelers = service.trip_of(quotation)
    return ", ".join(part for part in (_passengers(travelers.adults, "Adult", "Adults"), _passengers(travelers.children, "Child", "Children"),
                                       _passengers(travelers.infants, "Infant", "Infants")) if part)


def _dates(leaves: str | None, back: str | None) -> str:
    days = [common.day(date.fromisoformat(value)) if value else "" for value in (leaves, back)]
    if days[0] and days[1]:
        return f"{days[0]} – {days[1]}"
    return f"Departs {days[0]}" if days[0] else f"Returns {days[1]}" if days[1] else ""


def _trip_box(quotation: Quotation) -> Box:
    trip, _ = service.trip_of(quotation)
    package = quotation.package
    if package:
        city = package.get("departure_city")
        title = package["name"] + (f" · from {city}" if city else "")
        dates = _dates(package.get("departure_date"), package.get("return_date"))
    else:
        # First departure to last arrival, as the flights say.
        flights = quotation.itinerary
        title = "Flight"
        leaves = (flights[0].get("departure_local") or "")[:10] if flights else ""
        lands = (flights[-1].get("arrival_local") or "")[:10] if flights else ""
        dates = _dates(leaves or (trip.departure_date.isoformat() if trip.departure_date else None), lands or None)
    line = " · ".join(part for part in (dates, _party(quotation), trip.cabin.replace("_", " ").capitalize() if trip.cabin and trip.cabin != "economy" else "") if part)
    return Box("Trip summary", title, [line] if line else [])


def _customer_box(quotation: Quotation) -> Box | None:
    contact = service.contact_line(quotation)
    if not (quotation.customer_name or contact):
        return None
    return Box("Prepared for", quotation.customer_name or "", [contact] if contact else [])


def _hotels(quotation: Quotation) -> Section:
    rooms = ", ".join(line["label"] for line in quotation.price_lines if line["kind"] in ROOM_KINDS and line["count"])
    rows = []
    for key, city, place in (("makkah", "Makkah", "to the Haram"), ("madinah", "Madinah", "to Masjid an-Nabawi")):
        hotel = quotation.package[key]
        nights = service.nights(hotel)
        stay = Cell()
        if nights is not None:
            stay = Cell(_dates(hotel["check_in"], hotel["check_out"]), [f"{nights} night{'' if nights == 1 else 's'}"])
        far = hotel.get("distance_m")
        rows.append([Cell(hotel["name"], [city], strong=True), stay, Cell(f"{far:,} m", [place]) if far is not None else Cell(),
                     Cell(rooms, [hotel["meals"]] if hotel.get("meals") else [])])
    return Section([Column("Hotel"), Column("Stay"), Column("Distance"), Column("Room / Meal")], rows, "Accommodation").trimmed()


def _passenger_table(quotation: Quotation) -> list[Section]:
    passengers = quotation.search_request.get("passengers") or []
    if not passengers:
        return []
    return [Section([Column("#", "c", "narrow"), Column("Name"), Column("Type")],
                    [[Cell(str(i)), Cell(p["name"]), Cell(p["type"].capitalize())] for i, p in enumerate(passengers, 1)], "Passengers")]


def _price_table(quotation: Quotation) -> Section | None:
    """Price per person, only when the sender ticked it."""
    if not service.added(quotation, "show_per_person"):
        return None
    umrah = bool(quotation.package)
    rows = []
    for line in quotation.price_lines:
        count = line["count"]  # a room rate with nobody booked in it is still quoted: the rate, without pax or amount
        label = line["label"]
        if line["kind"] in ROOM_KINDS:
            label = f"Adult · {label}" if line["kind"] == "sharing" else f"Adult · {label} room"
        rows.append([Cell(label), Cell(str(count) if count else ""), Cell(money(line["price_minor"], quotation.currency)),
                     Cell(money(line["price_minor"] * count, quotation.currency) if count else "")])
    if not rows:
        return None
    return Section([Column("Description"), Column("Pax", "c"), Column("Rate / pax" if umrah else "Fare / pax", "r"), Column("Amount", "r")],
                   rows, "Package price" if umrah else "Air fares")


def _extras(quotation: Quotation) -> list[Section]:
    currency = quotation.currency
    visas, services = [], []
    hotels = common.hotel_section([line for line in quotation.extra_lines or [] if line["kind"] == "hotel"], currency,
                                  "Additional accommodation" if quotation.package else "Accommodation")
    for line in quotation.extra_lines or []:
        if line["kind"] == "hotel":
            continue
        amount = extra_amount(line)
        shown = money(amount, currency) if amount else "Included"
        if line["kind"] == "visa":
            visas.append([Cell(line["country"], strong=True), Cell(line["visa_type"], [line["entries"]]), Cell(line["processing_time"]),
                          Cell(str(line["passengers"])), Cell(money(line["fee_minor"], currency)), Cell(shown)])
        else:
            services.append([Cell(line["name"]), Cell(str(line["quantity"])), Cell(money(line["rate_minor"], currency)), Cell(shown)])
    sections = [hotels] if hotels else []
    if visas:
        sections.append(Section([Column("Country"), Column("Visa"), Column("Processing"), Column("Pax", "c"), Column("Fee / pax", "r"),
                                 Column("Amount", "r")], visas, "Visa services"))
    if services:
        sections.append(Section([Column("Service"), Column("Qty", "c"), Column("Rate", "r"), Column("Amount", "r")], services,
                                "Transport & other services" if quotation.package else "Other services"))
    return sections


def _totals(quotation: Quotation, document: Document) -> None:
    currency = quotation.currency
    if quotation.discount_minor or quotation.tax_minor or (quotation.price_lines and service.added(quotation, "show_per_person") and not document.total_label):
        document.rows.append(("Subtotal", money(quotation.subtotal_minor, currency)))
    if quotation.discount_minor:
        document.rows.append(("Discount", f"– {money(quotation.discount_minor, currency)}"))
    if quotation.tax_minor:
        document.rows.append(("Tax", money(quotation.tax_minor, currency)))
    document.bar = (document.total_label or "Total package price", money(quotation.total_minor, currency))
    if quotation.show_balance:
        document.after = [("Amount received", money(quotation.received_minor, currency), False),
                          ("Balance due", money(quotation.total_minor - quotation.received_minor, currency), True)]


def document(quotation: Quotation, at: datetime) -> Document:
    quotation = replace(quotation, itinerary=common.with_durations(quotation.itinerary))
    brand = common.brand(quotation.agency_id, {
        "agency_name": quotation.agency_name, "has_logo": quotation.has_logo, "tagline": quotation.tagline,
        "contact_phone": quotation.contact_phone, "contact_email": quotation.contact_email, "website": quotation.website,
        "office_address": quotation.office_address})
    manual = service.is_manual(quotation)
    meta: list[list[tuple[str, str]]] = []
    if quotation.search_request.get("pnr"):
        meta.append([("PNR", quotation.search_request["pnr"])])
    elif quotation.number:
        meta.append([("Quote", f"Q-{quotation.number}")])
    meta.append([("Date", common.day(quotation.created_at.astimezone(base.PKT)))])
    result = Document("QUOTATION", brand, meta, title=f"{brand.name} quotation", style="q")
    if quotation.status(at) == "expired":
        result.alert = _EXPIRED
    result.boxes = [box for box in (_customer_box(quotation), _trip_box(quotation)) if box]
    result.sections = common.flight_sections(quotation.itinerary, _flight_rows(quotation))
    if quotation.package:
        result.sections.append(_hotels(quotation))
    result.sections += _passenger_table(quotation)
    if manual:
        prices = _price_table(quotation)
        result.sections += ([prices] if prices else []) + _extras(quotation)
    if quotation.package:
        ticks = quotation.package["inclusions"]
        result.included = [name.capitalize() for name in ("visa", "transport", "ziyarat", "ticket") if ticks.get(name)]
        missing = "Ticket not included" if not quotation.itinerary and not ticks.get("ticket") else None
        result.included_notes = [note for note in (quotation.package.get("transport_note"), missing) if note]
    # searched and typed flights (travelian#558) and group fares (travelian#576): one template
    if (service.product_of(quotation) == "flight" or service.is_group(quotation)) and not quotation.package:
        flight_quotation.apply(quotation, result)
        if manual:
            result.sections += _passenger_table(quotation) + _extras(quotation)
    _totals(quotation, result)
    if manual:
        if service.added(quotation, "show_validity"):
            result.valid_until = base.pkt(quotation.valid_until)
        result.terms = [line for line in (quotation.refund_note, quotation.notes) if line]
        result.terms += [line.strip() for line in (quotation.quote_terms or "").splitlines() if line.strip()]
    elif service.is_group(quotation):
        result.terms = [group_terms.TERM]
    result.terms = result.terms or result.standard_terms or list(_STANDARD_TERMS)
    if result.terms:
        result.terms_heading, result.bullets = "Terms & conditions", True
    return result
