"""The flight quotation (travelian#558; docs/design/documents/flight-quotation-sample.html in the website repo): searched
and typed flights. One row per flight with the layovers between, each passenger type's fare with the markup inside it,
and never a status, a supplier, a cost or a margin."""

from __future__ import annotations

import re
from datetime import datetime

from app.db.quotations import Quotation
from app.documents import common
from app.documents.common import money
from app.documents.model import Cell, Column, Document, Section
from app.services import baggage, itinerary_pdf as base, quotations as service

_TERMS = ("Fares and availability are subject to change until tickets are issued.",
          "Cancellation and change charges apply as per airline policy.",
          "Departure and arrival times are local times.")
_UNKNOWN = "Baggage info not available"
_HIGHER_CABIN = re.compile(r"premium|business|first", re.I)
_TYPES = {"ADT": "Adult", "CHD": "Child", "INF": "Infant"}


def _allowance(text: str | None, searched: bool) -> baggage.Baggage:
    # A searched fare stores the short form, where a bare "7 kg" is the hand bag alone; typed by hand it is the checked one.
    bare = re.fullmatch(r"\s*(\d+)\s*kg\s*", text or "", re.I)
    if searched and bare:
        return baggage.Baggage(hand_kg=int(bare[1]), checked_kg=0)
    return baggage.parse_text(text)


def _baggage(text: str | None, searched: bool) -> Cell:
    bags = _allowance(text, searched)
    typed = (text or "").strip()
    keep = typed and not searched and not re.search(r"supplier|subject to|null|undefined|check with", typed, re.I)
    return Cell(typed) if keep and not bags.known else bags_cell(bags)


def bags_cell(bags: baggage.Baggage) -> Cell:
    """'Hand Bag: 7 KG' over 'Checked Bag: 20 KG'."""
    if not bags.known:
        return Cell(_UNKNOWN)
    checked = ""
    if bags.no_checked:
        checked = "Not included"
    elif bags.pieces:
        checked = (f"{bags.pieces} × {bags.piece_kg} KG" if bags.piece_kg else f"{bags.pieces} piece{'' if bags.pieces == 1 else 's'}")
    elif bags.bag_kgs:
        checked = " / ".join(f"{kg} KG" for kg in bags.bag_kgs)
    elif bags.checked_kg:
        checked = f"{bags.checked_kg} KG"
    pairs = ([("Hand Bag: ", f"{bags.hand_kg} KG")] if bags.hand_kg else []) + ([("Checked Bag: ", checked)] if checked else [])
    return Cell(pairs=pairs) if pairs else Cell(_UNKNOWN)


def meal_state(value) -> bool | None:
    """Whether a meal is included, as the fare says it; None when it doesn't say (supplier text is never printed)."""
    text = str(value).strip().casefold() if value is not None else ""
    if text in ("1", "yes", "true", "y", "meal included", "included", "meal: included"):
        return True
    if text in ("0", "no", "false", "n", "no meal", "not included", "meal not included", "none", "meal: not included"):
        return False
    return None


def with_meal(cell: Cell, value) -> Cell:
    """The baggage cell with its third line, 'Meal: Included' or 'Meal: Not included'; unchanged when the meal is unknown."""
    state = meal_state(value)
    if state is not None:
        cell.pairs = [*cell.pairs, ("Meal: ", "Included" if state else "Not included")]
    return cell


def _refundable(stored: list[dict]) -> bool | None:
    """One journey is one fare: refundable only when every part says so; unknown when any part doesn't say."""
    states = [part.get("refundable") for part in stored]
    return None if not states or any(state is None for state in states) else all(states)


def _flights_of(stored: dict) -> list[dict]:
    """A searched connection is stored as one journey with its flights inside; a typed flight is its own flight."""
    parts = stored.get("segments") or []
    if len(parts) < 2:
        return [stored]
    flights = []
    for part in parts:
        flight = {**stored, **part, "stops": 0, "stop_cities": [], "layovers": []}
        other = part.get("airline_code") and part["airline_code"] != stored.get("airline_code")
        if other and not part.get("airline_name"):  # never another airline's name (and so its logo) on this flight
            flight["airline_name"] = None
        flights.append(flight)
    return flights


def _place(code: str | None) -> str:
    code = (code or "").upper()
    name = common.city_name(code)
    return f"{name} ({code})" if name != code else code


def _layover(before: dict, after: dict) -> str:
    wait = ""
    try:
        gap = datetime.fromisoformat(after["departure_local"]) - datetime.fromisoformat(before["arrival_local"])
        wait = common.span(int(gap.total_seconds() // 60))
    except (KeyError, TypeError, ValueError):
        pass
    arrives, leaves = (before.get("destination") or "").upper(), (after.get("origin") or "").upper()
    text = f"Change airport: {arrives} to {leaves}" if arrives != leaves else f"Layover in {_place(arrives)}"
    return f"{text} · {wait}" if wait else text


def _journey_minutes(flights: list[dict]) -> int | None:
    """Door to door, waiting included."""
    from app.services import pnr_converter

    first, last = flights[0], flights[-1]
    if len(flights) == 1 and first.get("duration_minutes"):
        return first["duration_minutes"]
    return pnr_converter.flight_minutes(first.get("origin"), last.get("destination"), first.get("departure_local"), last.get("arrival_local"))


def sections(itinerary: list[dict], cabin: str, bags, last: str = "Baggage") -> list[Section]:
    """A table per journey: a row per flight (bags(flight) makes its baggage cell) with the layovers between."""
    journeys: list[tuple[tuple, list[dict], list[dict]]] = []
    for stored in itinerary:
        key = (stored.get("leg") or 0, stored.get("direction") or "outbound")
        if not journeys or journeys[-1][0] != key:
            journeys.append((key, [], []))
        journeys[-1][1].extend(_flights_of(stored))
        journeys[-1][2].append(stored)
    found = []
    for (leg, direction), flights, parts in journeys:
        rows, banners, stops = [], {}, len(flights) - 1
        for index, flight in enumerate(flights):
            if index:
                banners[index] = _layover(flights[index - 1], flight)
            airline = common.airline_cell(flight, name_first=True)
            fare = flight.get("fare_name") or ""
            shown = cabin.replace("_", " ").title() if _HIGHER_CABIN.search(cabin) else fare if _HIGHER_CABIN.search(fare) else ""
            if shown:
                airline.sub = [*airline.sub, shown]
            rows.append([airline, common.airport_cell(flight.get("origin"), flight.get("departure_local"), split=True),
                         common.airport_cell(flight.get("destination"), flight.get("arrival_local"), split=True),
                         bags(flight)])
            # A stop inside one flight number (or typed as "stops / via"): said under that flight.
            inside = service.stops_line(flight, False)
            if inside:
                stops += flight.get("stops") or len(flight.get("stop_cities") or [])
                banners[index + 1] = inside
        label = f"Flight {leg}" if leg else "Return" if direction == "return" else "Outbound"
        route = f"{common.city_name(flights[0].get('origin'))} → {common.city_name(flights[-1].get('destination'))}"
        count = "Direct" if not stops else f"{stops} stop{'' if stops == 1 else 's'}"
        heading = " · ".join(part for part in (label, route, common.span(_journey_minutes(flights)), count) if part)
        found.append(Section([Column("Flight"), Column("Departure"), Column("Arrival"), Column(last)], rows, heading, banners, _refundable(parts)))
    return found


def fare_rows(quotation: Quotation) -> list[tuple[str, int, int]]:
    """(description, passengers, amount). The amounts add up to the price before discount and tax, markup included."""
    if service.is_manual(quotation):
        return [(line["label"], line["count"], line["price_minor"] * line["count"]) for line in quotation.price_lines if line["count"]]
    total = quotation.fare_minor + quotation.markup_minor
    _, travelers = service.trip_of(quotation)
    stored = quotation.search_request.get("passenger_prices") or []
    if not stored:  # saved before each type's fare was kept: it is split only when there is nothing to split
        counts = [(name, count) for name, count in (("Adult", travelers.adults), ("Child", travelers.children), ("Infant", travelers.infants)) if count]
        label = counts[0][0] if len(counts) == 1 else "Air fare"
        return [(label, sum(count for _, count in counts), total)]
    # The markup is shared by adults and children (an infant's fare carries none); what doesn't divide goes on the first row.
    heads = sum(line["count"] for line in stored if line["type"] != "INF") or 1
    extra = total - sum(line["each_minor"] * line["count"] for line in stored)
    share = extra // heads
    rows = [(_TYPES[line["type"]], line["count"], line["count"] * (line["each_minor"] + (share if line["type"] != "INF" else 0)))
            for line in stored]
    spare = total - sum(amount for _, _, amount in rows)
    rows[0] = (rows[0][0], rows[0][1], rows[0][2] + spare)
    return rows


def _fares(quotation: Quotation) -> Section | None:
    rows = [[Cell(label), Cell(str(count)), Cell(money(round(amount / count), quotation.currency) if " " not in label else ""),
             Cell(money(amount, quotation.currency))] for label, count, amount in fare_rows(quotation) if count]
    if not rows:
        return None
    return Section([Column("Description"), Column("Pax", "r"), Column("Fare / pax", "r"), Column("Amount", "r")], rows, "Air fares")


def apply(quotation: Quotation, result: Document) -> None:
    """Turns the shared quotation document into the flight one: header, customer line, flight tables, fares and total."""
    result.kind, result.style, result.logo_only = "FLIGHT QUOTATION", "q fq fquote", True
    result.flow_footer, result.prepared_label = True, "TO"
    company = quotation.agency_name or result.brand.name if quotation.agency_id else "Travelian Private Limited"
    result.signature = " · ".join(part for part in (quotation.prepared_by, company) if part)
    number = [("Quote", f"Q-{quotation.number}")] if quotation.number and not quotation.search_request.get("pnr") else []
    if quotation.search_request.get("pnr"):
        number = [("PNR", quotation.search_request["pnr"])]
    if quotation.revision > 1:
        number.append(("Rev", str(quotation.revision)))
    meta = [number] if number else []
    meta.append([("Date", common.day(quotation.created_at.astimezone(base.PKT)))])
    result.meta = meta
    # A typed quotation prints the number only when its sender ticked it; a searched one has a number only to be printed.
    phone = quotation.customer_phone if quotation.show_contact else None
    result.boxes = []
    if quotation.customer_name or phone:
        result.prepared = (quotation.customer_name or "", phone or "")
    fares = _fares(quotation)
    searched = not service.is_manual(quotation)
    flights = sections(quotation.itinerary, service.trip_of(quotation)[0].cabin or "", lambda flight: with_meal(_baggage(flight.get("baggage"), searched), flight.get("meal")),
                       "Baggage & meal")
    if len(flights) == 1:  # one journey: nothing to tell apart
        flights[0].heading = flights[0].heading.removeprefix("Outbound · ")
    result.sections = [*flights, *([fares] if fares else [])]
    result.standard_terms = list(_TERMS)
    result.total_label = "Total price"
