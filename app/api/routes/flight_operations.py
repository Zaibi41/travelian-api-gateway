"""Flight Operations lists (read-only, back office only: super_admin and staff; others 403).

Group departures without final PNR: paid group bookings with no final PNR whose first flight leaves within the next
48 hours, soonest first. Group bookings awaiting final PNR (the Dashboard tracker, travelian#13): every paid group
booking with no final PNR that hasn't left yet, plus group Ticket Sale Entries awaiting their final PNR (travelian#298),
soonest first. Supplier names only for viewers allowed to see them; never supplier PNRs.
"""

from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

from fastapi import APIRouter
from fastapi.concurrency import run_in_threadpool

from app.api.routes.admin_dashboard import Viewer, _now, _read_bookings
from app.core.config import settings
from app.core.field_visibility import FINANCE
from app.db import finance_ops, payment_tests
from app.db.bookings import BookingRow
from app.schemas.flight_operations import (GroupAwaitingFinalPnr, GroupAwaitingFinalPnrItem, GroupDeparture,
                                           GroupDeparturesWithoutFinalPnr)
from app.schemas.group_ticketing import PROVIDER_NAMES
from app.services.admin_bookings import customer_or_agency, route_of

router = APIRouter(prefix="/admin/flight-operations", tags=["flight operations"],
                   responses={403: {"description": "Not back office."}, 503: {"description": "Booking data is not available."}})

WINDOW_HOURS = 48
#: Nothing left to do for these: cancelled, ticketed, or never a booking.
_DONE = ("cancelled", "ticket_issued", "hold_unrecorded")


def departure_at(booking: BookingRow) -> datetime | None:
    segment = (booking.itinerary or [{}])[0]
    try:
        value = datetime.fromisoformat(str(segment.get("departure_local") or ""))
    except ValueError:
        return None
    return value if value.tzinfo else value.replace(tzinfo=ZoneInfo(settings.dashboard_timezone))


def _awaiting(booking: BookingRow) -> bool:
    return booking.product == "group" and booking.payment_status == "paid" and not booking.final_pnr and booking.status not in _DONE


def group_departures_without_final_pnr(rows: list[BookingRow], now: datetime, hours: int = WINDOW_HOURS) -> GroupDeparturesWithoutFinalPnr:
    items = []
    for booking in rows:
        if not _awaiting(booking):
            continue
        leaves = departure_at(booking)
        if leaves is None or not now <= leaves <= now + timedelta(hours=hours):
            continue
        first = (booking.itinerary or [{}])[0]
        items.append(GroupDeparture(booking_id=booking.booking_id, departure_at=leaves, route=route_of(booking.itinerary),
                                    airline_name=first.get("airline_name"), flight_number=first.get("flight_number"),
                                    customer_or_agency=customer_or_agency(booking)))
    items.sort(key=lambda item: (item.departure_at, item.booking_id))
    return GroupDeparturesWithoutFinalPnr(window_hours=hours, total=len(items), items=items)


@router.get("/group-departures-without-final-pnr", response_model=GroupDeparturesWithoutFinalPnr, response_model_exclude_none=True)
async def group_departures(viewer: Viewer):
    """Paid group bookings without a final PNR departing within 48 hours, soonest first."""
    rows = await run_in_threadpool(_read_bookings)
    return group_departures_without_final_pnr(rows, _now())


def group_bookings_awaiting_final_pnr(rows: list[BookingRow], now: datetime, hours: int = WINDOW_HOURS,
                                      sales: list[finance_ops.AwaitingFinalPnr] | None = None, *,
                                      supplier_names: bool = False) -> GroupAwaitingFinalPnr:
    """Every paid group booking, and every group Ticket Sale Entry, still waiting for its final PNR. One that has already left
    is not tracked any more; one with no flight recorded is kept (last), so it isn't lost. Rs 10 payment tests are never
    bookings to track. supplier_name only for viewers who may see supplier names (the gateway decides)."""
    soon = now + timedelta(hours=hours)
    items = []
    for booking in rows:
        if not _awaiting(booking) or booking.provider == payment_tests.PROVIDER:
            continue
        leaves = departure_at(booking)
        if leaves is not None and leaves < now:
            continue
        first = (booking.itinerary or [{}])[0]
        items.append(GroupAwaitingFinalPnrItem(
            booking_id=booking.booking_id, departure_at=leaves, departs_soon=leaves is not None and leaves <= soon,
            route=route_of(booking.itinerary), airline_name=first.get("airline_name"), flight_number=first.get("flight_number"),
            customer_or_agency=customer_or_agency(booking),
            supplier_name=PROVIDER_NAMES.get(booking.provider or "", booking.provider) if supplier_names else None))
    for sale in sales or []:
        items.append(GroupAwaitingFinalPnrItem(
            booking_id=f"TSE-{sale.number}", kind="ticket_sale", ticket_sale_number=sale.number, departure_at=sale.departure_at,
            departs_soon=sale.departure_at is not None and sale.departure_at <= soon, route=sale.route, airline_name=sale.airline,
            flight_number=sale.flight_number, return_departure_at=sale.return_departure_at,
            return_flight_number=sale.return_flight_number, customer_or_agency=f"{sale.customer} ({sale.agency})" if sale.agency else sale.customer,
            supplier_name=sale.supplier_name if supplier_names else None))
    items.sort(key=lambda item: (item.departure_at is None, item.departure_at or now, item.booking_id))
    return GroupAwaitingFinalPnr(window_hours=hours, total=len(items), departs_soon=sum(item.departs_soon for item in items), items=items)


@router.get("/group-bookings-awaiting-final-pnr", response_model=GroupAwaitingFinalPnr, response_model_exclude_none=True)
async def group_awaiting_final_pnr(viewer: Viewer):
    """Every paid group booking still waiting for the supplier's final PNR (not yet departed), soonest first."""
    rows = await run_in_threadpool(_read_bookings)
    now = _now()
    # Ticket Sale Entries: staff without Finance see only the ones they submitted, as on Ticket Sale Entry.
    own = None if viewer.can(FINANCE) else viewer.user_id
    sales = await run_in_threadpool(finance_ops.awaiting_final_pnr, now, own)
    return group_bookings_awaiting_final_pnr(rows, now, sales=sales, supplier_names=viewer.visibility.supplier_names)
