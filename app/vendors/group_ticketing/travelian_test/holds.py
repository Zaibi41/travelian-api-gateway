"""Seat holds of the test group (travelian#432). Nothing is sent anywhere: a hold, a release, a price check and an issue are
only records of ours (the seats left are counted from our own bookings, see inventory.py)."""

from __future__ import annotations

import secrets

from app.schemas.group_ticketing import GroupTicket
from app.schemas.live_flights import HoldContact, HoldPassenger
from app.services.group_ticketing_view import GroupMoney, supplier_cost


class TravelianTestHoldProvider:
    supports_issue = True
    issue_unavailable_reason = ""
    can_release = True
    supplier_hold_notice = None
    hold_minutes = 30

    async def hold(self, ticket: GroupTicket, passengers: list[HoldPassenger], contact: HoldContact):
        from app.services.group_holds import HeldSeats  # late import: group_holds imports this module

        cost = supplier_cost(ticket)
        return HeldSeats(pnr="TEST" + secrets.token_hex(3).upper(), supplier_ref=f"TEST-{secrets.token_hex(8)}", cost_per_adult=cost)  # type: ignore[arg-type]

    async def price(self, held) -> GroupMoney:
        return GroupMoney(amount_minor=held.cost_per_adult.amount_minor * held.adults, currency=held.cost_per_adult.currency)

    async def release(self, held) -> None:
        return None

    async def issue(self, held, cost_per_adult: GroupMoney) -> list[str]:
        return [f"TEST{secrets.randbelow(10**10):010d}" for _ in range(held.adults)]
