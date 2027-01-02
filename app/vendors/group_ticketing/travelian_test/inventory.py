"""The test group of "Travelian Test" (travelian#432): made-up Group Ticketing seats at Rs 20 per passenger, to test hold, release,
payment, issue and refund. It calls nothing.

One group per day for the next DAYS days on LHE - DXB, SEATS seats each. The seats left are worked out from the held and booked test
bookings of that day (a release or an expiry gives them back), so the seat count, hold and release can be tested.
"""

from __future__ import annotations

from datetime import date, timedelta

from sqlalchemy import text

from app.core.test_provider import TEST_PROVIDER
from app.db import agencies
from app.schemas.group_ticketing import GroupInventory, GroupLeg, GroupTicket
from app.vendors.flights.travelian_test.fares import TRIP_MINOR

NAME = TEST_PROVIDER
SEATS = 6
DAYS = 14
ORIGIN, DESTINATION = "LHE", "DXB"
PRICE_RS = str(TRIP_MINOR // 100)  # the same price as a test flight
FLIGHT = "TT200"
AIRLINE = "Test Air"
#: Bookings that still use a seat: held (not past its time), being paid, or ticketed.
_SEATS_USED = """
    SELECT left(b.itinerary -> 0 ->> 'departure_local', 10) AS day, count(t.id) AS seats
    FROM bookings b JOIN booking_travelers t ON t.booking_id = b.id
    WHERE b.provider_id = :p AND b.product = 'group'
      AND (b.booking_status IN ('paid_not_ticketed', 'ticket_issued')
           OR (b.booking_status = 'held' AND (b.hold_expires_at IS NULL OR b.hold_expires_at > now())))
    GROUP BY 1"""


def used_by_day() -> dict[str, int]:
    with agencies.application_engine().begin() as connection:
        return {row["day"]: int(row["seats"]) for row in connection.execute(text(_SEATS_USED), {"p": TEST_PROVIDER}).mappings()}


def tickets(today: date, used: dict[str, int]) -> list[GroupInventory]:
    groups = []
    for offset in range(7, 7 + DAYS):
        day = (today + timedelta(days=offset)).isoformat()
        leg = GroupLeg(direction="outbound", flight_number=FLIGHT, origin=ORIGIN, destination=DESTINATION, departure_date=day,
                       departure_time="10:00", arrival_date=day, arrival_time="13:00", baggage="20", hand_carry="7", meal="Yes")
        sector = f"{ORIGIN} - {DESTINATION}"
        ticket = GroupTicket(vendor=NAME, departure_date=day, sector=sector, airline=AIRLINE, price=PRICE_RS, currency="PKR",
                             remaining=max(SEATS - used.get(day, 0), 0), meal="Yes", baggage="20", hand_carry="7", legs=[leg],
                             subparts=[{"test_group": day}], supplier_group_id=f"TEST-GROUP-{day}")
        groups.append(GroupInventory(id=f"{NAME}:{day}", vendor=NAME, sector=sector, airline=AIRLINE, tickets=[ticket]))
    return groups


async def fetch_inventory() -> list[GroupInventory]:
    from starlette.concurrency import run_in_threadpool

    return tickets(date.today(), await run_in_threadpool(used_by_day))
