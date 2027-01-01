"""What each caller receives from Group Ticketing (spec v3.0 D23).

Everyone allowed to search: departure, route, airline, seats, baggage, meal, a
gateway-served logo and the selling price (listing price + configured markup; no
markup set means markup 0, so the listing price).
Only with "see supplier names": supplier and supplier PNR.
Raw supplier segments require both permissions because they may contain costs.
Only with "see cost and margin": supplier cost. Agency roles never get either.
"""

from __future__ import annotations

import re
import time
from datetime import datetime, timedelta, timezone
from decimal import ROUND_CEILING, ROUND_HALF_UP, Decimal, InvalidOperation
from typing import Any, Literal

from pydantic import BaseModel, Field, computed_field

from app.core.test_provider import TEST_PROVIDER
from app.core.config import settings
from app.core.field_visibility import FieldVisibility
from app.schemas.group_ticketing import GroupInventory, GroupSource, GroupTicket
from app.services import group_terms, supplier_logos
from app.services.baggage import Baggage, from_group
from app.services import suppliers
from app.services.group_ticketing import group_ticket_id, route_of, stock_label

from uuid import NAMESPACE_URL, uuid5


class GroupMoney(BaseModel):
    amount_minor: int = Field(description="Integer minor units (paisa for PKR).")
    currency: str


class GroupLegView(BaseModel):
    direction: Literal["outbound", "return"]
    flight_number: str | None = None
    origin: str | None = None
    destination: str | None = None
    departure_date: str | None = None
    departure_time: str | None = None
    arrival_date: str | None = None
    arrival_time: str | None = None
    baggage: str | None = Field(None, description="Checked baggage in kg, e.g. '20'.")
    hand_carry: str | None = Field(None, description="Hand carry in kg, e.g. '7'.")
    baggage_label: str | None = Field(None, description="Baggage as shown, hand carry first: '7+20 kg', or 'Baggage: check with airline'.")
    baggage_detail: str | None = Field(None, description="In full words, e.g. '7 kg hand carry + 20 kg checked'.")
    meal: Literal["Yes", "No"] | None = None


class GroupFareTerms(BaseModel):
    """Group fares are non-refundable and non-changeable. The texts to show, word for word (app.services.group_terms)."""

    version: str
    notice: str = Field(description="Above the results: the rule in one line.")
    acknowledgement: str = Field(description="The tick box on the staff hold form; this exact text is stored with the booking.")
    refund: Literal["Non-refundable"] = "Non-refundable"


class GroupTicketView(BaseModel):
    id: str
    fare_terms: GroupFareTerms = Field(default_factory=lambda: GroupFareTerms(
        version=group_terms.VERSION, notice=group_terms.TERM, acknowledgement=group_terms.STAFF_TEXT))
    updated_at: str | None = None
    sold: str | int | None = None
    departure_date: str | None = None
    departure_time: str | None = Field(None, description="HH:MM of the first segment, when the supplier sends it.")
    sector: str | None = None
    airline: str | None = None
    logo_url: str | None = Field(None, description="Gateway path for the airline logo.")
    flight_number: str | None = Field(None, description="Outbound flight number, e.g. 9P700.")
    remaining: int | None = None
    baggage: str | int | None = Field(None, description="Checked baggage of the outbound leg in kg.")
    hand_carry: str | int | None = Field(None, description="Hand carry of the outbound leg in kg.")
    baggage_label: str | None = Field(None, description="Outbound baggage as shown, hand carry first: '7+20 kg', or 'Baggage: check with airline'.")
    baggage_detail: str | None = Field(None, description="In full words, e.g. '7 kg hand carry + 20 kg checked'.")
    meal: Literal["Yes", "No"] | None = None
    ticket_type: str | int | None = None
    legs: list[GroupLegView] = Field(default_factory=list, description="Every flight, outbound then return.")
    selling_price: GroupMoney | None = Field(None, description="Per adult: listing price + markup (0 when none is set). Omitted only when the provider sent no usable price.")
    child_selling_price: GroupMoney | None = Field(None, description="Per child (2-11), same markup; only when the supplier sends a child price.")
    infant_selling_price: GroupMoney | None = Field(None, description="Per infant (under 2), same markup; only when the supplier sends an infant price.")
    party_total: GroupMoney | None = Field(None, description="Selling total for the travelers searched (adults, children, infants), "
                                          "each at its own price. Omitted when a searched passenger type has no price.")
    only_adult_fares: bool | None = Field(None, description="True when children or infants were searched but the supplier "
                                          "prices this fare for adults only (no child or infant price).")
    test: bool | None = Field(None, description="True on the Travelian test group (Rs 20 a seat, nothing real is booked): show a \"Test flight\" "
                              "badge with text. Sent to everyone who is shown it; it names no supplier.")
    testing: bool | None = Field(None, description="True when this fare's supplier is still Testing. Only sent to Super Admin and Admin "
                                 "(with supplier names); never to agencies or the website.")
    public_label: str | None = Field(None, description="The collection name set for this group supplier (Integrations). Never the supplier's name.")
    category: str | None = Field(None, description="The category set for this group supplier (Integrations), e.g. Umrah.")
    stock: Literal["supplier", "owned"] = Field("supplier", description="Supplier stock or Travelian-owned stock. Never names the supplier.")
    needs_passport_issue_date: bool | None = Field(None, description="Sent (true) when a hold on this fare needs every traveler's passport issue date.")
    can_hold: bool = Field(False, description="Whether Hold seats can be used on this fare: its source holds seats and it has a price.")
    hold_unavailable_reason: str | None = Field(None, description="Why Hold seats is off for this fare, when it is.")
    hold_confirmation: str | None = Field(None, description="Set when Hold seats makes a real booking that can't be cancelled from Travelian: "
                                                            "show this and ask to confirm before holding.")
    supplier: str | None = Field(None, description="Only with the supplier names permission.")
    pnr: str | None = Field(None, description="Supplier PNR. Only with the supplier names permission.")
    group_source: GroupSource | None = Field(None, description="Provider, supplier PNR, group and ticket IDs. Only with the supplier names permission.")
    subparts: list[dict[str, Any]] | None = Field(None, description="Raw supplier segments. Requires both supplier names and cost and margin permissions.")
    supplier_cost: GroupMoney | None = Field(None, description="Only with the cost and margin permission.")
    child_supplier_cost: GroupMoney | None = Field(None, description="Only with the cost and margin permission.")
    infant_supplier_cost: GroupMoney | None = Field(None, description="Only with the cost and margin permission.")


class Party(BaseModel):
    """The travelers searched (gateway#105)."""

    adults: int = 1
    children: int = 0
    infants: int = 0


class GroupView(BaseModel):
    id: str
    sector: str
    airline: str | None = None
    logo_url: str | None = None
    tickets: list[GroupTicketView]


class GroupInventoryView(BaseModel):
    data: list[GroupView]


class SearchValidity(BaseModel):
    """Issue 395: how long a group search's results are shown for, the same time as a flight search. Display only:
    nothing is refused after it."""
    expires_at: datetime

    @computed_field(description="Seconds left until expires_at when this answer was sent. Count down from this: it does not depend on the device's clock.")
    @property
    def expires_in_seconds(self) -> int:
        return max(0, round(self.expires_at.timestamp() - time.time()))

    @classmethod
    def starting_now(cls) -> "SearchValidity":
        return cls(expires_at=datetime.now(timezone.utc) + timedelta(minutes=settings.flight_search_valid_minutes))


class GroupSearchView(SearchValidity, GroupInventoryView):
    """The website's and staff/agency search answer. Partner and inventory answers stay GroupInventoryView."""


_TIME = re.compile(r"^([01]\d|2[0-3]):[0-5]\d")


def _cost(raw, ticket: GroupTicket) -> GroupMoney | None:
    """A supplier price as sent ("95,000", 95000) in minor units; None for no price ("Price on call", 0, empty)."""
    try:
        amount = Decimal(str(raw).replace(",", "").strip())
    except (InvalidOperation, ValueError):
        return None
    if not amount.is_finite() or amount <= 0:
        return None
    currency = (ticket.currency or settings.group_ticketing_default_currency).strip().upper()
    return GroupMoney(amount_minor=int((amount * 100).quantize(Decimal("1"), ROUND_HALF_UP)), currency=currency)


def supplier_cost(ticket: GroupTicket) -> GroupMoney | None:
    return _cost(ticket.price, ticket)


def type_costs(ticket: GroupTicket) -> dict[str, GroupMoney]:
    """gateway#105: the supplier's price per passenger type it sends: adult always (when priced), child and infant only
    when the supplier gives them."""
    costs = {kind: cost for kind, cost in (("adult", supplier_cost(ticket)), ("child", _cost(ticket.child_price, ticket)),
                                         ("infant", _cost(ticket.infant_price, ticket))) if cost is not None}
    return costs


def selling_price(cost: GroupMoney | None, ticket: GroupTicket | None = None, channel: str = "b2c",
                  agency_id: str | None = None) -> GroupMoney | None:
    """Listing price + percent + fixed, rounded up to a whole unit, then the pricing rule for the ticket's supplier, route,
    airline and channel (Rs per passenger or a percentage of the listing price, may be negative), then the agency's own rule
    (agency_id; app.services.agency_pricing, never below the listing price). An unset markup counts as 0. None when there is no listing price, or a
    rule would leave nothing to pay."""
    if cost is None:
        return None
    if ticket is not None and ticket.vendor == TEST_PROVIDER:  # travelian#432: the test group costs Rs 20, with no markup and no rule
        return cost if cost.amount_minor > 0 else None
    percent = settings.group_ticketing_markup_percent or Decimal("0")
    fixed = settings.group_ticketing_markup_fixed_minor or 0
    raw = Decimal(cost.amount_minor) * (1 + percent / 100) + fixed
    whole = (raw / 100).quantize(Decimal("1"), ROUND_CEILING) * 100
    amount = int(whole) + (pricing_rule(ticket, cost.currency, channel, cost.amount_minor) if ticket is not None else 0)
    if amount > 0 and ticket is not None and agency_id:
        from app.services import agency_pricing

        rules = agency_pricing.parts(agency_id, "groups", ticket.vendor, _airline_of(ticket), cost.currency)
        amount = agency_pricing.apply(amount, cost.amount_minor, rules)
    return GroupMoney(amount_minor=amount, currency=cost.currency) if amount > 0 else None


_FLIGHT_AIRLINE = re.compile(r"^\s*([A-Z][A-Z0-9]|[0-9][A-Z])[\s-]*\d", re.IGNORECASE)


def pricing_rule(ticket: GroupTicket, currency: str, channel: str, cost_minor: int = 0) -> int:
    """The pricing rule's amount per passenger for a group ticket (0 when none applies): a fixed amount, or a percentage
    of the listing price (cost_minor; group suppliers send only a total)."""
    from app.services import flight_pricing_rules

    return flight_pricing_rules.adjustment(ticket.vendor, None, _airline_of(ticket), currency, product="groups", channel=channel,
                                             cost_minor=cost_minor, route=route_of(ticket))


def _airline_of(ticket: GroupTicket) -> str | None:
    """The airline code of the first outbound flight number, for the pricing rules."""
    first = next((leg for leg in _legs(ticket) if leg.direction == "outbound"), None)
    match = _FLIGHT_AIRLINE.match(str((first.flight_number if first else None) or ""))
    return match.group(1).upper() if match else None


def _kilos(value: str | int | None) -> Decimal | None:
    text = str(value if value is not None else "").casefold().replace("kg", "").strip()
    try:
        number = Decimal(text) if text else None
    except InvalidOperation:
        return None
    return number if number is not None and number.is_finite() and number >= 0 else None


def group_baggage(checked: str | int | None, hand_carry: str | int | None) -> Baggage:
    return from_group(checked, hand_carry)


def baggage_text(checked: str | int | None, hand_carry: str | int | None) -> str | None:
    """Group baggage in the short form (app.services.baggage), hand carry first: 7 and 20 -> '7+20 kg'; hand carry
    only -> '7 kg hand carry'; checked only -> '20 kg checked'. None when neither is known."""
    found = from_group(checked, hand_carry)
    return found.short() if found.known else None


def _departure_time(ticket: GroupTicket) -> str | None:
    for part in ticket.subparts[:1]:
        value = str(part.get("departure_time") or "")
        if _TIME.match(value):
            return value[:5]
    return None


def meal_text(value: str | int | None) -> Literal["Yes", "No"] | None:
    """Suppliers send 1/0, 'Yes'/'No' or 'yes'/'no'; anything else is unknown."""
    text = str(value).strip().casefold() if value is not None else ""
    if text in ("1", "yes", "true", "y"):
        return "Yes"
    if text in ("0", "no", "false", "n"):
        return "No"
    return None


def _legs(ticket: GroupTicket) -> list[GroupLegView]:
    return [GroupLegView(direction="return" if leg.direction == "return" else "outbound", flight_number=leg.flight_number,
                         origin=leg.origin, destination=leg.destination, departure_date=leg.departure_date, departure_time=leg.departure_time,
                         arrival_date=leg.arrival_date, arrival_time=leg.arrival_time, baggage=leg.baggage, hand_carry=leg.hand_carry,
                         baggage_label=group_baggage(leg.baggage, leg.hand_carry).short(), baggage_detail=group_baggage(leg.baggage, leg.hand_carry).detail(),
                         meal=meal_text(leg.meal) or meal_text(ticket.meal)) for leg in ticket.legs]


def ticket_source(ticket: GroupTicket) -> GroupSource | None:
    return GroupSource.of(ticket.vendor, ticket.pnr, ticket.supplier_group_id, ticket.supplier_ticket_id)


def ticket_view(ticket: GroupTicket, visibility: FieldVisibility, channel: str = "b2c", party: Party | None = None,
                agency_id: str | None = None) -> GroupTicketView:
    cost = supplier_cost(ticket)
    costs = type_costs(ticket)
    legs = _legs(ticket)
    first = next((leg for leg in legs if leg.direction == "outbound"), legs[0] if legs else None)
    view = GroupTicketView(
        id=group_ticket_id(ticket), updated_at=ticket.updated_at, sold=ticket.sold,
        departure_date=ticket.departure_date, departure_time=_departure_time(ticket) or (first.departure_time if first else None), sector=ticket.sector,
        airline=ticket.airline, logo_url=supplier_logos.register(ticket.airline_logo, supplier_logos.airline_label(ticket.airline, first.flight_number if first else None)),
        flight_number=first.flight_number if first else None,
        remaining=ticket.remaining, baggage=ticket.baggage, hand_carry=ticket.hand_carry,
        baggage_label=group_baggage(ticket.baggage, ticket.hand_carry).short(), baggage_detail=group_baggage(ticket.baggage, ticket.hand_carry).detail(),
        meal=meal_text(ticket.meal) or (first.meal if first else None),
        ticket_type=ticket.ticket_type, legs=legs, selling_price=selling_price(cost, ticket, channel, agency_id),
        stock=stock_label(ticket.vendor), **suppliers.group_labels(ticket.vendor), test=True if ticket.vendor == TEST_PROVIDER else None,
    )
    view.child_selling_price = selling_price(costs.get("child"), ticket, channel, agency_id)
    view.infant_selling_price = selling_price(costs.get("infant"), ticket, channel, agency_id)
    if party is not None:
        _party_price(view, party)
    view.hold_unavailable_reason = hold_unavailable_reason(ticket.vendor, view.selling_price, visibility)
    view.can_hold = view.hold_unavailable_reason is None
    view.hold_confirmation = hold_confirmation(ticket.vendor, visibility) if view.can_hold else None
    view.needs_passport_issue_date = True if ticket.vendor in NEEDS_PASSPORT_ISSUE_DATE else None
    if visibility.supplier_names:
        view.supplier, view.pnr = ticket.vendor, ticket.pnr
        view.testing = True if suppliers.is_testing(ticket.vendor) else None
        view.group_source = ticket_source(ticket)
    if visibility.supplier_names and visibility.cost_and_margin:
        view.subparts = ticket.subparts
    if visibility.cost_and_margin:
        view.supplier_cost = cost
        view.child_supplier_cost, view.infant_supplier_cost = costs.get("child"), costs.get("infant")
    return view


def _party_price(view: GroupTicketView, party: Party) -> None:
    """The searched travelers' total, each type at its own selling price (gateway#105); never an adult price used for
    a child or an infant. A searched type without a price: no total, and only_adult_fares when it is a child or infant."""
    each = {"adult": view.selling_price, "child": view.child_selling_price, "infant": view.infant_selling_price}
    counts = {"adult": party.adults, "child": party.children, "infant": party.infants}
    missing = [kind for kind, number in counts.items() if number and each[kind] is None]
    if party.children or party.infants:
        view.only_adult_fares = bool(missing) and "adult" not in missing
    if missing or view.selling_price is None:
        return
    view.party_total = GroupMoney(amount_minor=sum(number * each[kind].amount_minor for kind, number in counts.items() if number),  # type: ignore[union-attr]
                                  currency=view.selling_price.currency)


NO_HOLD_PROVIDER = "Holding isn't available for this provider"
# Dhillu & Sahi's documented API (login, groups, check availability, add booking, booking
# detail) has no hold, release or cancel call. Names the supplier, so only for viewers with
# the supplier names permission; everyone else gets NO_HOLD_PROVIDER.
NO_HOLD_API = {"dhillu_sahi": "Dhillu & Sahi has no hold API", "al_haider": "Holding is not wired for Al Haider yet",
               "fsd_ameer_e_millat": "FSD Ameer-e-Millat has no hold and no cancel: it is booked by staff after payment"}
#: Suppliers whose hold refuses a passport without its issue date.
NEEDS_PASSPORT_ISSUE_DATE = {"al_ayyan"}
NO_PRICE = "The provider sent no price for this fare"


def hold_confirmation(vendor: str, visibility: FieldVisibility) -> str | None:
    """The wording to confirm before a hold that books at the supplier. Names it only for supplier-name viewers."""
    from app.services.group_holds import provider_for  # late import: group_holds imports this module

    if not getattr(provider_for(vendor), "books_on_hold", False):
        return None
    name = "FSD Ameer-e-Millat" if visibility.supplier_names and vendor == "fsd_ameer_e_millat" else "the supplier"
    return f"Holding these seats creates a real booking at {name}. It cannot be cancelled from Travelian."


def hold_unavailable_reason(vendor: str, price: GroupMoney | None, visibility: FieldVisibility | None = None) -> str | None:
    """Why Hold seats is off for a fare (None: it can be used). Checked again when the hold is placed."""
    from app.services.group_holds import provider_for  # late import: group_holds imports this module

    if provider_for(vendor) is None:
        if visibility is not None and visibility.supplier_names and vendor in NO_HOLD_API:
            return NO_HOLD_API[vendor]
        return NO_HOLD_PROVIDER
    if price is None:
        return NO_PRICE
    return None


def inventory_view(groups: list[GroupInventory], visibility: FieldVisibility, channel: str = "b2c", party: Party | None = None,
                   agency_id: str | None = None) -> GroupInventoryView:
    return GroupInventoryView(data=[
        GroupView(
            id=str(uuid5(NAMESPACE_URL, f"travelian:group-ticketing:{group.vendor}:{group.id}")),
            sector=group.sector, airline=group.airline, logo_url=supplier_logos.register(group.airline_logo, group.airline),
            tickets=[ticket_view(ticket, visibility, channel, party, agency_id) for ticket in group.tickets],
        )
        for group in groups
    ])
