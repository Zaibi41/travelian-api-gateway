"""The demo adapter of the "Travelian Test" provider (travelian#380): three made-up flights on any route. It calls nothing.

The fare name is the scenario, so staff see which fare does what:
TEST Success, TEST Price change, TEST Hold expires, TEST Issue fails, TEST Issue unknown.
Cancel and refund: any held test booking. Payment pending: a held booking that isn't paid yet.

travelian#432: every test fare costs Rs 20 per passenger (each type), in all, whatever the trip. A round trip shares it
between its two directions and a multi-city trip between its legs (the first leg takes the remainder), so a traveler's
total stays Rs 20. Nobody adds a margin or a pricing rule to it (app.services.live_flights.sell, exact).
"""

from __future__ import annotations

from dataclasses import dataclass, replace
from datetime import date, datetime, timedelta

from app.services.baggage import Baggage

SUCCESS, PRICE_CHANGE, HOLD_EXPIRES, ISSUE_FAILS, ISSUE_UNKNOWN = (
    "TEST Success", "TEST Price change", "TEST Hold expires", "TEST Issue fails", "TEST Issue unknown")
#: The whole price of a test trip per passenger (Rs 20), whatever the passenger type.
TRIP_MINOR = 2_000
#: Added to each traveler's price when a "TEST Price change" fare is checked again (Rs 10).
PRICE_STEP_MINOR = 1_000
HOLD_MINUTES = 24 * 60
SHORT_HOLD_MINUTES = 5


@dataclass(frozen=True)
class Fare:
    name: str
    adult_minor: int
    baggage: Baggage
    meal: str | None


@dataclass(frozen=True)
class Flight:
    airline_code: str
    airline_name: str
    flight_number: str
    origin: str
    destination: str
    departure_local: str
    arrival_local: str
    duration_minutes: int
    stop_cities: tuple[str, ...]
    segments: tuple[dict, ...]
    fares: tuple[Fare, ...]

    @property
    def stops(self) -> int:
        return len(self.stop_cities)

    @property
    def signature(self) -> str:
        return f"{self.flight_number}@{self.departure_local}"


_OFFERS = (
    ("PF", "AirSial", "PF901", "07:00", (), (Fare(SUCCESS, TRIP_MINOR, Baggage(hand_kg=7, checked_kg=20), "Meal included"),
                                              Fare(PRICE_CHANGE, TRIP_MINOR, Baggage(hand_kg=7, checked_kg=30), None))),
    ("9P", "Fly Jinnah", "9P902", "11:30", ("DXB",), (Fare(HOLD_EXPIRES, TRIP_MINOR, Baggage(), None),
                                                      Fare(SUCCESS, TRIP_MINOR, Baggage(hand_kg=10, checked_kg=25), None))),
    ("PK", "PIA", "PK903", "16:45", ("KHI", "DOH"), (Fare(ISSUE_FAILS, TRIP_MINOR, Baggage(hand_kg=7, checked_kg=20), None),
                                                      Fare(ISSUE_UNKNOWN, TRIP_MINOR, Baggage(hand_kg=7, pieces=2, piece_kg=23), None))),
)


def share(parts: int, part: int = 0) -> int:
    """This leg's part of the Rs 20 of a trip of `parts` legs or directions: equal parts, the first one takes the remainder."""
    return TRIP_MINOR // parts + (TRIP_MINOR % parts if part == 0 else 0)


def flights(origin: str, destination: str, day: date, parts: int = 1, part: int = 0) -> list[Flight]:
    """The three test flights of one direction or leg; `parts` and `part`: which part of the Rs 20 trip price it carries."""
    out = []
    for code, airline, number, time, stops, fares in _OFFERS:
        fares = tuple(replace(fare, adult_minor=share(parts, part)) for fare in fares)
        stop_cities = tuple(city for city in stops if city not in (origin, destination))
        points = [origin, *stop_cities, destination]
        leaves = datetime.combine(day, datetime.strptime(time, "%H:%M").time())
        segments, at = [], leaves
        for index, (start, end) in enumerate(zip(points, points[1:])):
            lands = at + timedelta(minutes=120)
            segments.append({"flight_number": f"{number[:2]}{int(number[2:]) + index * 10}", "airline_code": code, "airline_name": airline,
                             "origin": start, "destination": end, "departure_local": at.strftime("%Y-%m-%dT%H:%M"),
                             "arrival_local": lands.strftime("%Y-%m-%dT%H:%M"), "duration_minutes": 120})
            at = lands + timedelta(minutes=90)
        arrives = segments[-1]["arrival_local"]
        out.append(Flight(code, airline, number, origin, destination, segments[0]["departure_local"], arrives,
                          int((datetime.fromisoformat(arrives) - leaves).total_seconds() // 60), stop_cities, tuple(segments), fares))
    return out


def cost_each(adult_minor: int) -> dict[str, int]:
    """The test "supplier" price per traveler type: the same for every type (Rs 20 per passenger, travelian#432)."""
    return {"ADT": adult_minor, "CHD": adult_minor, "INF": adult_minor}
