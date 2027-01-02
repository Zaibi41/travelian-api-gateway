import json
import logging
from collections.abc import Awaitable, Callable
from datetime import date
from uuid import NAMESPACE_URL, uuid5

from app.core.config import settings
from app.schemas.group_ticketing import GroupInventory, GroupTicket
from app.core.test_provider import TEST_PROVIDER
from app.db import test_ledger
from app.services import suppliers
from app.services.group_arrival import correct_arrival_dates
from app.services.vendor_fanout import gather_vendor_calls
from app.vendors.group_ticketing.al_ayyan.inventory import fetch_inventory as fetch_al_ayyan_inventory
from app.vendors.group_ticketing.al_ayyan.inventory import is_configured as al_ayyan_is_configured
from app.vendors.group_ticketing.al_haider.inventory import fetch_inventory as fetch_al_haider_inventory
from app.vendors.group_ticketing.al_haider.inventory import is_configured as al_haider_is_configured
from app.vendors.group_ticketing.dhillu_sahi.inventory import fetch_inventory as fetch_dhillu_sahi_inventory
from app.vendors.group_ticketing.dhillu_sahi.inventory import is_configured as dhillu_sahi_is_configured
from app.vendors.group_ticketing.fsd_ameer_e_millat.inventory import fetch_inventory as fetch_fsd_inventory
from app.vendors.group_ticketing.fsd_ameer_e_millat.inventory import is_configured as fsd_is_configured
from app.vendors.group_ticketing.skypass.inventory import fetch_inventory as fetch_skypass_inventory
from app.vendors.group_ticketing.skypass.inventory import is_configured as skypass_is_configured

logger = logging.getLogger(__name__)


class GroupInventoryUnavailable(RuntimeError):
    """No configured group inventory supplier returned a usable response."""


#: Group stock Travelian owns would come from this source; every configured vendor today is a supplier.
OWNED_SOURCE = "travelian"


def sector_codes(sector: str | None) -> tuple[str, str] | None:
    """'LHE - DMM' -> ('LHE', 'DMM'): first and last airport of a sector."""
    parts = [part.strip().upper() for part in (sector or "").split("-") if part.strip()]
    return (parts[0], parts[-1]) if len(parts) >= 2 and all(len(part) == 3 and part.isalpha() for part in (parts[0], parts[-1])) else None


def route_of(ticket: GroupTicket) -> str | None:
    """The route a pricing rule names: where the outbound journey starts and ends, e.g. 'LHE-JED' (also for a return
    fare). From the outbound flights, else the sector; None when neither says."""
    outbound = [leg for leg in ticket.legs or [] if leg.direction == "outbound"]
    if outbound and outbound[0].origin and outbound[-1].destination:
        ends = [outbound[0].origin, outbound[-1].destination]
    else:
        parts = [part.strip() for part in (ticket.sector or "").split("-") if part.strip()]
        # A sector that comes back to where it started ('LHE-JED-LHE') is a return: the outbound ends at the second airport.
        ends = [parts[0], parts[1] if parts[0].upper() == parts[-1].upper() else parts[-1]] if len(parts) >= 2 else []
    codes = [str(code).strip().upper() for code in ends]
    return "-".join(codes) if len(codes) == 2 and all(len(code) == 3 and code.isalpha() for code in codes) else None


def stock_label(vendor: str) -> str:
    """'owned' for Travelian's own group stock, 'supplier' otherwise. Safe for every viewer: it never names the supplier."""
    return "owned" if vendor == OWNED_SOURCE else "supplier"


class TicketNotFound(LookupError):
    def __init__(self, status: int, message: str):
        super().__init__(message)
        self.status = status
        self.message = message


async def find_ticket(ticket_id: str, fetch: Callable[[], Awaitable[list[GroupInventory]]] | None = None) -> GroupTicket:
    """One ticket from refreshed combined inventory by its opaque ID (no supplier detail endpoint is
    called). 503 inventory down, 404 gone, 409 ambiguous."""
    try:
        groups = await (fetch or fetch_all_group_inventory)()
    except GroupInventoryUnavailable as exc:
        raise TicketNotFound(503, "Group inventory is temporarily unavailable") from exc
    matches = [ticket for group in groups for ticket in group.tickets if group_ticket_id(ticket) == ticket_id]
    if not matches:
        raise TicketNotFound(404, "Ticket is not available in current inventory")
    if len(matches) != 1:
        raise TicketNotFound(409, "Ticket selection is ambiguous; refresh inventory")
    return matches[0]


def get_group_inventory_vendors() -> list[tuple[str, Callable[[], Awaitable[list[GroupInventory]]]]]:
    """Registry of configured group inventory suppliers; add vendors only with their API contracts."""
    vendors: list[tuple[str, Callable[[], Awaitable[list[GroupInventory]]]]] = []
    if suppliers.test_any_on() and test_ledger.ready():  # travelian#432: the test group, only while a Super Admin switch shows it somewhere
        from app.vendors.group_ticketing.travelian_test.inventory import fetch_inventory as fetch_test_inventory

        vendors.append((TEST_PROVIDER, fetch_test_inventory))
    if dhillu_sahi_is_configured():
        vendors.append(("dhillu_sahi", fetch_dhillu_sahi_inventory))
    if skypass_is_configured():
        vendors.append(("skypass", fetch_skypass_inventory))
    if al_haider_is_configured():
        vendors.append(("al_haider", fetch_al_haider_inventory))
    if al_ayyan_is_configured():
        vendors.append(("al_ayyan", fetch_al_ayyan_inventory))
    if fsd_is_configured():  # off unless FSD_AMEER_E_MILLAT_ENABLED; a Testing provider (Super Admin and Admin only) until made Live
        vendors.append(("fsd_ameer_e_millat", fetch_fsd_inventory))
    return vendors


async def fetch_all_group_inventory(viewer=None) -> list[GroupInventory]:
    """viewer: an agency's search, which calls only the agency's providers (issue 378)."""
    stored = await suppliers.current()  # Integrations: a supplier turned off isn't searched
    vendors = [(name, call) for name, call in get_group_inventory_vendors()
               if name == TEST_PROVIDER or stored.get(name, {}).get("enabled", True)]  # the test group has its own switches
    if not vendors:
        raise GroupInventoryUnavailable("Group inventory is not configured")
    if suppliers.is_agency(viewer):
        vendors = [(name, call) for name, call in vendors if suppliers.visible_to(name, viewer)]
        if not vendors:
            return []

    results, issues, outcomes = await gather_vendor_calls(vendors, allow_empty_result=True)
    for outcome in outcomes:
        if outcome.vendor == TEST_PROVIDER:
            continue  # nothing is called, so there is no supplier health to keep
        suppliers.record(outcome.vendor, outcome.status == "success", outcome.error_code)
    for vendor, groups in results.items():
        logger.info(
            "Group inventory supplier returned records",
            extra={"vendor": vendor, "group_count": len(groups)},
        )
    for issue in issues:
        logger.warning(
            "Group inventory supplier unavailable",
            extra={"vendor": issue.vendor, "error_code": issue.code},
        )

    if not results:
        raise GroupInventoryUnavailable("Group inventory is temporarily unavailable")

    return correct_arrival_dates([group for vendor_groups in results.values() for group in vendor_groups])


def staff_only_vendors() -> set[str]:
    """Suppliers only Travelian's staff may see for now (Al Ayyan on its test system, or before it is opened)."""
    from app.vendors.group_ticketing.al_ayyan import inventory as al_ayyan

    return {al_ayyan.NAME} if al_ayyan.staff_only() else set()


def ticket_currency(ticket) -> str:
    return (getattr(ticket, "currency", None) or settings.group_ticketing_default_currency).strip().upper()


def ticket_hidden_for(ticket, viewer) -> bool:
    """Whether this viewer may not be served this group fare: a supplier only staff may see for now, a Testing supplier
    (Super Admin and Admin only), a supplier the agency doesn't have, a test listing while "Show test fares" is off or, for agencies and the website, a fare priced in a currency other than PKR (issue 377).
    `viewer` is a user or a role name; None is the strictest (agency machine integrations)."""
    from app.core.field_visibility import BACK_OFFICE_ROLES

    role = viewer if isinstance(viewer, str) or viewer is None else getattr(viewer, "role", None)
    if role not in BACK_OFFICE_ROLES and ticket.vendor in staff_only_vendors():
        return True
    if suppliers.test_listing_hidden(ticket.vendor, getattr(ticket, "airline", None), viewer):
        return True
    return not suppliers.visible_to(ticket.vendor, viewer) or not suppliers.currency_allowed(ticket_currency(ticket), role)


def for_viewer(groups: list[GroupInventory], viewer=None) -> list[GroupInventory]:
    """What this viewer may see: whole groups of a hidden supplier go, and single fares in another currency go (a group with
    none left goes too). viewer None: the website / agency machines (the strictest)."""
    shown = []
    for group in groups:
        tickets = [ticket for ticket in group.tickets if not ticket_hidden_for(ticket, viewer)]
        if tickets:
            shown.append(group if len(tickets) == len(group.tickets) else group.model_copy(update={"tickets": tickets}))
        elif not group.tickets and not ticket_hidden_for(group, viewer):  # an empty group is kept as it was
            shown.append(group)
    return shown


def for_customers(groups: list[GroupInventory]) -> list[GroupInventory]:
    """What the website and agencies may see."""
    return for_viewer(groups, None)


def filter_group_inventory(
    groups: list[GroupInventory],
    *,
    origin: str | None = None,
    destination: str | None = None,
    departure_date: date | None = None,
    adults: int = 1,
    children: int = 0,
    infants: int = 0,
) -> list[GroupInventory]:
    """Filter normalized group inventory (one-way and return) by any of: outbound origin, outbound destination,
    departure date; and by known remaining seats. Empty filters match everything. Tickets and groups come back in
    departure date order (undated last)."""
    origin = (origin or "").strip().upper() or None
    destination = (destination or "").strip().upper() or None
    filtered: list[GroupInventory] = []

    for group in groups:
        matching_tickets = []
        for ticket in group.tickets:
            codes = sector_codes(ticket.sector)
            if (origin or destination) and codes is None:
                continue
            if origin and codes[0] != origin:
                continue
            if destination and codes[1] != destination:
                continue
            if departure_date and ticket.departure_date != departure_date.isoformat():
                continue
            # Keep inventory with unknown capacity visible; filter out only known insufficient stock.
            # gateway#105: every traveler counted against the seats left (an infant too: suppliers count them).
            if ticket.remaining is not None and ticket.remaining < adults + children + infants:
                continue
            matching_tickets.append(ticket)

        if matching_tickets:
            matching_tickets.sort(key=_date_key)
            filtered.append(group.model_copy(update={"tickets": matching_tickets}))
    filtered.sort(key=lambda group: _date_key(group.tickets[0]))
    return filtered


def _date_key(ticket: GroupTicket) -> tuple[bool, str]:
    return (not ticket.departure_date, ticket.departure_date or "")


def group_ticket_id(ticket: GroupTicket) -> str:
    """Identify the supplier record without exposing supplier routing in the ID.

    Exclude mutable price, capacity and timestamp so a refresh can return updated
    values. No source ordering or synthetic PNR is used. Ambiguous matches must
    be rejected by selection rather than choosing an arbitrary record.
    """
    identity = {
        key: getattr(ticket, key)
        for key in ("vendor", "pnr", "departure_date", "sector", "ticket_type", "subparts")
    }
    return str(uuid5(NAMESPACE_URL, json.dumps(identity, sort_keys=True)))
