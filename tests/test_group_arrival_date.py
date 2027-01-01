"""An overnight group flight given the departure date as its arrival date lands the next day; nothing else changes."""

import asyncio
from unittest.mock import AsyncMock, patch

import pytest

from app.schemas.group_ticketing import GroupInventory, GroupLeg, GroupTicket
from app.services import group_ticketing
from app.services.group_arrival import correct_arrival_dates


def ticket(origin, destination, departs, arrives, departure_date="2027-01-04", arrival_date="2027-01-04") -> GroupTicket:
    leg = GroupLeg(direction="outbound", origin=origin, destination=destination, departure_date=departure_date,
                   departure_time=departs, arrival_date=arrival_date, arrival_time=arrives)
    return GroupTicket(vendor="skypass", departure_date="2027-01-04", sector=f"{origin} - {destination}", legs=[leg],
                       subparts=[{"arrival_date": arrival_date}])


def groups(item: GroupTicket) -> list[GroupInventory]:
    return [GroupInventory(id="g", vendor=item.vendor, sector=item.sector, tickets=[item])]


def arrival(item: GroupTicket) -> str | None:
    return correct_arrival_dates(groups(item))[0].tickets[0].legs[0].arrival_date


@pytest.mark.parametrize("item, expected", [
    (ticket("LHE", "JED", "21:20", "01:35"), "2027-01-05"),  # westbound overnight, given as the same day
    (ticket("LHE", "JED", "21:20:00", "01:35:00"), "2027-01-05"),
    (ticket("LHE", "JED", "21:20", "01:35", arrival_date="2027-01-05"), "2027-01-05"),  # already right
    (ticket("JED", "LHE", "02:00", "09:30"), "2027-01-04"),  # eastbound, same day
    (ticket("LHE", "DXB", "23:00", "23:30"), "2027-01-04"),  # westbound, lands 1.5 hours later the same day
    (ticket("LHE", "JED", "21:20", "01:35", "2027-01-31", "2027-01-31"), "2027-02-01"),
    (ticket("LHE", "ZZZ", "21:20", "01:35"), "2027-01-04"),  # unknown time zone
    (ticket("Lahore", "JED", "21:20", "01:35"), "2027-01-04"),  # a city name, not an airport code
    (ticket("LHE", "JED", None, "01:35"), "2027-01-04"),
    (ticket("LHE", "JED", "21:20", None), "2027-01-04"),
    (ticket("LHE", "JED", "9:20 PM", "01:35"), "2027-01-04"),  # unreadable time
    (ticket("LHE", "JED", "21:20", "01:35", arrival_date=None), None),  # no arrival date given: none added
    (ticket("LHE", "JED", "21:20", "01:35", departure_date=None), "2027-01-04"),
    (ticket("LHE", "JED", "21:20", "01:35", arrival_date="04/01/2027"), "04/01/2027"),
    (ticket("LHE", "JED", "21:20", "01:35", arrival_date="2027-01-01"), "2027-01-01"),  # one day would not explain it
])
def test_only_an_arrival_that_is_not_after_its_departure_moves(item, expected):
    assert arrival(item) == expected


def test_ticket_id_and_raw_segments_are_unchanged():
    item = ticket("LHE", "JED", "21:20", "01:35")
    fixed = correct_arrival_dates(groups(item))[0].tickets[0]
    assert group_ticketing.group_ticket_id(fixed) == group_ticketing.group_ticket_id(item)
    assert fixed.subparts == [{"arrival_date": "2027-01-04"}]


def test_the_combined_inventory_every_surface_reads_is_corrected():
    fetch = AsyncMock(return_value=groups(ticket("LHE", "JED", "21:20", "01:35")))
    with patch.object(group_ticketing, "get_group_inventory_vendors", lambda: [("skypass", fetch)]), \
         patch.object(group_ticketing.suppliers, "current", AsyncMock(return_value={})):
        found = asyncio.run(group_ticketing.fetch_all_group_inventory())
    assert found[0].tickets[0].legs[0].arrival_date == "2027-01-05"
