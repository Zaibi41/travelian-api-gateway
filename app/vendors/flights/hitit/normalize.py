"""Hitit Crane NDC 20.1 AirShopping: the request we send and the answer -> flights and fares (server side only).

Answer shape (IATA_AirShoppingRS, as in Hitit's PIA samples and the UAT on 8 Dec 2026):
- DataLists: PaxList (PaxID, PTC), PaxSegmentList (PaxSegmentID, Dep/Arrival {IATA_LocationCode,
  AircraftScheduledDateTime with the airport's UTC offset}, Duration PT1H55M, MarketingCarrierInfo/OperatingCarrierInfo
  {CarrierDesigCode, CarrierName, *FlightNumberText}), PaxJourneyList (PaxJourneyID, PaxSegmentRefID...),
  OriginDestList (OriginCode, DestCode, PaxJourneyRefID...), ServiceDefinitionList and BaggageAllowanceList
  (checked weight per segment: ServiceDefinition -> BaggageAllowanceRefID -> MaximumWeightMeasure, TypeCode Checked).
- OffersGroup/CarrierOffers/Offer: OfferID, OwnerCode, JourneyOverview (the PaxJourneyRefIDs it covers), TotalPrice,
  OfferItem per passenger type: Price/TotalAmount (CurCode) is the price of ONE passenger of that item; FareDetail
  (PaxRefID, FareComponent {FareBasisCode, FareTypeCode = the brand, e.g. ECO LIGHT / SMART / FREEDOM, RBD, CabinType}),
  Service (PaxRefID + PaxSegmentRefID + ServiceDefinitionRefID: baggage), OfferItemPaymentTimeLimit.
- ShoppingResponse/ShoppingResponseRefID: needed by the later OfferPrice / OrderCreate calls.
A round trip or multi-city answer prices all journeys together (one offer covers several journeys).
"""

from __future__ import annotations

import xml.etree.ElementTree as ET
from dataclasses import dataclass, field
from datetime import date, datetime
from decimal import ROUND_HALF_UP, Decimal, InvalidOperation
from xml.sax.saxutils import escape

from app.services.baggage import Baggage
from app.vendors.flights.hitit.client import local

NS_RQ = "http://www.iata.org/IATA/2015/00/2020.1/IATA_AirShoppingRQ"
#: Cabins verified with Hitit's samples. Others are not searched until Hitit confirms their codes.
CABINS = {"economy": "Y"}
PTCS = ("ADT", "CHD", "INF")


# ---------- request ----------

def air_shopping_envelope(journeys: list[tuple[str, str, date]], counts: dict[str, int], *, agency: str, currency: str = "PKR",
                          cabin: str = "Y") -> bytes:
    """IATA_AirShoppingRQ as in Hitit's samples: one OriginDestCriteria per journey (one-way, round trip or multi-city)
    and one Pax per passenger."""
    criteria = "".join(
        "<OriginDestCriteria><DestArrivalCriteria><IATA_LocationCode>{d}</IATA_LocationCode></DestArrivalCriteria>"
        "<OriginDepCriteria><Date>{day}</Date><IATA_LocationCode>{o}</IATA_LocationCode></OriginDepCriteria>"
        "<PreferredCabinType><CabinTypeCode>{c}</CabinTypeCode></PreferredCabinType></OriginDestCriteria>".format(
            o=escape(origin), d=escape(destination), day=day.isoformat(), c=escape(cabin))
        for origin, destination, day in journeys)
    paxs, number = [], 0
    for ptc in PTCS:
        for _ in range(max(counts.get(ptc, 0), 0)):
            number += 1
            paxs.append(f"<ns1:Pax><ns1:PaxID>SH{number}</ns1:PaxID><ns1:PTC>{ptc}</ns1:PTC></ns1:Pax>")
    return (
        '<SOAP-ENV:Envelope xmlns:SOAP-ENV="http://schemas.xmlsoap.org/soap/envelope/" xmlns:ns1="' + NS_RQ + '">'
        "<SOAP-ENV:Body><ns1:IATA_AirShoppingRQ><ns1:MessageDoc><ns1:RefVersionNumber>20.1</ns1:RefVersionNumber></ns1:MessageDoc>"
        f"<ns1:Party><ns1:Sender><ns1:TravelAgency><AgencyID>{escape(agency)}</AgencyID></ns1:TravelAgency></ns1:Sender></ns1:Party>"
        f"<ns1:Request><ns1:FlightRequest>{criteria}</ns1:FlightRequest><ns1:Paxs>{''.join(paxs)}</ns1:Paxs>"
        f"<ns1:ResponseParameters><ns1:CurParameter><ns1:RequestedCurCode>{escape(currency)}</ns1:RequestedCurCode></ns1:CurParameter>"
        "<ns1:LangUsage><ns1:LangCode>EN</ns1:LangCode></ns1:LangUsage></ns1:ResponseParameters>"
        "<ns1:ShoppingCriteria><ns1:ConnectionCriteria><ns1:InterlineInd>false</ns1:InterlineInd></ns1:ConnectionCriteria></ns1:ShoppingCriteria>"
        "</ns1:Request></ns1:IATA_AirShoppingRQ></SOAP-ENV:Body></SOAP-ENV:Envelope>"
    ).encode()


# ---------- answer ----------

def _kids(element: ET.Element | None, name: str) -> list[ET.Element]:
    return [child for child in element if local(child.tag) == name] if element is not None else []


def _kid(element: ET.Element | None, name: str) -> ET.Element | None:
    return next(iter(_kids(element, name)), None)


def _text(element: ET.Element | None, *path: str) -> str | None:
    for name in path:
        element = _kid(element, name)
    value = (element.text or "").strip() if element is not None else ""
    return value or None


def _all(root: ET.Element, name: str) -> list[ET.Element]:
    return [element for element in root.iter() if local(element.tag) == name]


def to_minor(element: ET.Element | None) -> tuple[int, str] | None:
    """An amount element ("24512.00", CurCode PKR) -> (minor units, currency), or None when unreadable."""
    if element is None or not (element.text or "").strip():
        return None
    try:
        amount = Decimal(element.text.strip())
    except InvalidOperation:
        return None
    currency = (element.get("CurCode") or "").strip().upper()
    if not currency or amount < 0:
        return None
    return int((amount * 100).quantize(Decimal("1"), ROUND_HALF_UP)), currency


def _local_time(value: str | None) -> str | None:
    """"2027-01-20T16:00:00+05:00" -> "2027-01-20T16:00" (the airport's own clock)."""
    return value[:16] if value and len(value) >= 16 and value[10] == "T" else None


def _minutes(iso: str | None) -> int | None:
    """"PT1H55M" -> 115."""
    if not iso or not iso.startswith("PT"):
        return None
    hours, _, rest = iso[2:].partition("H") if "H" in iso else ("0", "", iso[2:])
    minutes = rest.rstrip("M") or "0"
    try:
        total = int(hours) * 60 + int(minutes)
    except ValueError:
        return None
    return total if total > 0 else None


def _between(departs: str | None, arrives: str | None) -> int | None:
    try:
        total = int((datetime.fromisoformat(arrives) - datetime.fromisoformat(departs)).total_seconds() // 60)
    except (TypeError, ValueError):
        return None
    return total if total > 0 else None


@dataclass(frozen=True)
class Fare:
    offer_id: str
    name: str
    currency: str
    #: Supplier price per passenger of each type, minor units: {"ADT": 2451200}.
    each: dict[str, int]
    total_minor: int
    journeys: tuple[str, ...]
    #: Hitit's passenger ids in this answer, in order: (("ADT", "ADTPax-1"), ...). OfferPrice / OrderCreate use them.
    passengers: tuple[tuple[str, str], ...] = ()
    expiration: str | None = None
    baggage: Baggage = field(default_factory=Baggage)
    fare_basis: tuple[str, ...] = ()

    @property
    def adult_each_minor(self) -> int | None:
        return self.each.get("ADT")


@dataclass(frozen=True)
class Flight:
    signature: str  # the PaxJourneyID
    direction: str
    origin: str
    destination: str
    airline_code: str | None
    airline_name: str | None
    flight_number: str | None
    departure_local: str | None
    arrival_local: str | None
    duration_minutes: int | None
    stops: int
    stop_cities: tuple[str, ...]
    segments: tuple[dict, ...]
    fares: tuple[Fare, ...]


@dataclass(frozen=True)
class Shopping:
    response_id: str | None
    journeys: dict[str, tuple[dict, ...]]  # PaxJourneyID -> its segments
    offers: tuple[Fare, ...]
    errors: tuple[str, ...] = ()


def _segment(raw: ET.Element) -> dict:
    marketing, operating = _kid(raw, "MarketingCarrierInfo"), _kid(raw, "OperatingCarrierInfo")
    code = (_text(marketing, "CarrierDesigCode") or "").upper() or None
    number = _text(marketing, "MarketingCarrierFlightNumberText") or ""
    departs, arrives = _text(raw, "Dep", "AircraftScheduledDateTime"), _text(raw, "Arrival", "AircraftScheduledDateTime")
    return {
        "flight_number": (f"{code}{number}" if code and number and not number.upper().startswith(code) else number) or None,
        "airline_code": code, "airline_name": (_text(marketing, "CarrierName") or "").title() or None,
        "operating": (_text(operating, "CarrierDesigCode") or "").upper() or None,
        "operating_name": (_text(operating, "CarrierName") or "").title() or None,
        "origin": (_text(raw, "Dep", "IATA_LocationCode") or "").upper() or None,
        "destination": (_text(raw, "Arrival", "IATA_LocationCode") or "").upper() or None,
        "departure_local": _local_time(departs), "arrival_local": _local_time(arrives),
        "departs_at": departs, "arrives_at": arrives,
        "duration_minutes": _minutes(_text(raw, "Duration")) or _between(departs, arrives),
    }


def _checked_kg(root: ET.Element) -> dict[str, int]:
    """ServiceDefinitionID -> checked kg, for the baggage definitions in the answer."""
    allowances = {}
    for allowance in _all(root, "BaggageAllowance"):
        if (_text(allowance, "TypeCode") or "").lower() != "checked":
            continue
        try:
            kg = int(Decimal(_text(allowance, "PieceAllowance", "PieceWeightAllowance", "MaximumWeightMeasure") or ""))
        except (InvalidOperation, ValueError):
            continue
        allowances[_text(allowance, "BaggageAllowanceID")] = kg
    found = {}
    for definition in _all(root, "ServiceDefinition"):
        ref = _text(definition, "ServiceDefinitionAssociation", "BaggageAllowanceRef", "BaggageAllowanceRefID")
        if ref in allowances and _text(definition, "ServiceDefinitionID"):
            found[_text(definition, "ServiceDefinitionID")] = allowances[ref]
    return found


def _offer(offer: ET.Element, ptc_of: dict[str, str], checked: dict[str, int]) -> Fare | None:
    offer_id = _text(offer, "OfferID")
    total = to_minor(_kid(_kid(offer, "TotalPrice"), "TotalAmount"))
    overview = _kid(offer, "JourneyOverview")
    journeys = tuple(dict.fromkeys(ref.text.strip() for ref in (_all(overview, "PaxJourneyRefID") if overview is not None else []) if ref.text))
    if not offer_id or total is None or not journeys:
        return None
    each: dict[str, int] = {}
    count: dict[str, int] = {}
    passengers: list[tuple[str, str]] = []
    names, basis, expiry, bag = [], [], None, None
    for item in _kids(offer, "OfferItem"):
        price = to_minor(_kid(_kid(item, "Price"), "TotalAmount"))
        # Every passenger the item prices: a FareDetail lists them all (two adults on one item: two PaxRefIDs).
        pax_ids = list(dict.fromkeys((ref.text or "").strip() for detail in _kids(item, "FareDetail") for ref in _kids(detail, "PaxRefID")
                                     if (ref.text or "").strip()))
        if price is None or price[1] != total[1] or not pax_ids:
            return None
        for pax_id in pax_ids:
            ptc = ptc_of.get(pax_id)
            if ptc not in PTCS or (ptc in each and each[ptc] != price[0]):
                return None  # a passenger we can't price for sure: the offer is left out rather than guessed
            each[ptc] = price[0]
            count[ptc] = count.get(ptc, 0) + 1
            passengers.append((ptc, pax_id))
        for detail in _kids(item, "FareDetail"):
            for component in _kids(detail, "FareComponent"):
                if _text(component, "FareTypeCode"):
                    names.append(_text(component, "FareTypeCode"))
                if _text(component, "FareBasisCode"):
                    basis.append(_text(component, "FareBasisCode"))
        expiry = expiry or _text(item, "OfferItemPaymentTimeLimit", "PaymentTimeLimitDate", "PaymentTimeLimitDateTime")
        if bag is None and "ADT" in (ptc_of.get(p) for p in pax_ids):
            kgs = [checked[ref.text.strip()] for ref in _all(item, "ServiceDefinitionRefID") if ref.text and ref.text.strip() in checked]
            bag = min(kgs) if kgs else None
    if sum(each[ptc] * number for ptc, number in count.items()) != total[0]:
        return None  # the per-passenger prices don't add up to the offer's total: not shown rather than guessed
    name = " / ".join(dict.fromkeys(n.title() for n in names)) or "Fare"
    return Fare(offer_id=offer_id, name=name, currency=total[1], each=each, total_minor=total[0], journeys=journeys,
                passengers=tuple(passengers), expiration=expiry, baggage=Baggage(checked_kg=bag) if bag is not None else Baggage(),
                fare_basis=tuple(dict.fromkeys(basis)))


def parse_shopping(root: ET.Element | None) -> Shopping:
    if root is None:
        return Shopping(None, {}, ())
    from app.vendors.flights.hitit.client import errors

    ptc_of = {_text(pax, "PaxID"): (_text(pax, "PTC") or "").upper() for pax in _all(root, "Pax") if _text(pax, "PaxID")}
    segments = {_text(raw, "PaxSegmentID"): _segment(raw) for raw in _all(root, "PaxSegment") if _text(raw, "PaxSegmentID")}
    journeys = {}
    for journey in _all(root, "PaxJourney"):
        refs = [_text(ref) or (ref.text or "").strip() for ref in _kids(journey, "PaxSegmentRefID")]
        parts = tuple(segments[ref] for ref in refs if ref in segments)
        if _text(journey, "PaxJourneyID") and parts and len(parts) == len(refs):
            journeys[_text(journey, "PaxJourneyID")] = parts
    checked = _checked_kg(root)
    offers = tuple(fare for fare in (_offer(offer, ptc_of, checked) for offer in _all(root, "Offer")) if fare is not None)
    response_id = next((ref.text.strip() for ref in _all(root, "ShoppingResponseRefID") if ref.text), None)
    return Shopping(response_id, journeys, offers, tuple(errors(root)))


def one_way_flights(shopping: Shopping, origin: str, destination: str) -> list[Flight]:
    """One Flight per journey from origin to destination, with every offer covering exactly that journey as a fare."""
    by_journey: dict[str, list[Fare]] = {}
    for fare in shopping.offers:
        if len(fare.journeys) == 1:
            by_journey.setdefault(fare.journeys[0], []).append(fare)
    flights = []
    for journey_id, fares in by_journey.items():
        parts = shopping.journeys.get(journey_id)
        if not parts or not all(s["origin"] and s["destination"] for s in parts):
            continue
        first, last = parts[0], parts[-1]
        if first["origin"] != origin or last["destination"] != destination:
            continue
        fares.sort(key=lambda fare: fare.total_minor)
        flights.append(Flight(
            signature=journey_id, direction="outbound", origin=first["origin"], destination=last["destination"],
            airline_code=first["airline_code"], airline_name=first["airline_name"], flight_number=first["flight_number"],
            departure_local=first["departure_local"], arrival_local=last["arrival_local"],
            duration_minutes=_between(first["departs_at"], last["arrives_at"]), stops=len(parts) - 1,
            stop_cities=tuple(s["destination"] for s in parts[:-1]), segments=parts, fares=tuple(fares),
        ))
    return flights
