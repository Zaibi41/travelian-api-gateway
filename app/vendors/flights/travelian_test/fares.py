"""The demo adapter of the "Travelian Test" provider (travelian#380): three made-up flights on any route. It calls nothing.

The fare name is the scenario, so staff see which fare does what:
TEST Success, TEST Price change, TEST Hold expires, TEST Issue fails, TEST Issue unknown.
Cancel and refund: any held test booking. Payment pending: a held booking that isn't paid yet.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date, datetime, timedelta

from app.services.baggage import Baggage

SUCCESS, PRICE_CHANGE, HOLD_EXPIRES, ISSUE_FAILS, ISSUE_UNKNOWN = (
    "TEST Success", "TEST Price change", "TEST Hold expires", "TEST Issue fails", "TEST Issue unknown")
#: Added to each traveler's price when a "TEST Price change" fare is checked again.
PRICE_STEP_MINOR = 100_000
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
    ("PF", "AirSial", "PF901", "07:00", (), (Fare(SUCCESS, 1_000_000, Baggage(hand_kg=7, checked_kg=20), "Meal included"),
                                              Fare(PRICE_CHANGE, 1_100_000, Baggage(hand_kg=7, checked_kg=30), None))),
    ("9P", "Fly Jinnah", "9P902", "11:30", ("DXB",), (Fare(HOLD_EXPIRES, 1_200_000, Baggage(), None),
                                                      Fare(SUCCESS, 1_350_000, Baggage(hand_kg=10, checked_kg=25), None))),
    ("PK", "PIA", "PK903", "16:45", ("KHI", "DOH"), (Fare(ISSUE_FAILS, 1_400_000, Baggage(hand_kg=7, checked_kg=20), None),
                                                      Fare(ISSUE_UNKNOWN, 1_500_000, Baggage(hand_kg=7, pieces=2, piece_kg=23), None))),
)


def flights(origin: str, destination: str, day: date) -> list[Flight]:
    out = []
    for code, airline, number, time, stops, fares in _OFFERS:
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
    """The test "supplier" price per traveler type: a child 75% of the adult, an infant 10%."""
    return {"ADT": adult_minor, "CHD": adult_minor * 3 // 4, "INF": adult_minor // 10}
