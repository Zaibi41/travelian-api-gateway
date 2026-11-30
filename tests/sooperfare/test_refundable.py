"""Whether a SooperFare fare can be refunded comes from SooperFare's is_refundable, next to the rule's own words."""

import json
from pathlib import Path

from app.vendors.flights.sooperfare import normalize

FIXTURES = Path(__file__).parent / "fixtures"


def fares(name: str, origin: str):
    results = normalize.parse_search(json.loads((FIXTURES / f"search_{name}.json").read_text()), origin, two_way=False)
    return [fare for result in results for option in result.options for flight in option.flights for fare in flight.fares]


def _origin(name: str) -> str:
    data = json.loads((FIXTURES / f"search_{name}.json").read_text())["data"]
    return data["providers"][0]["legs"][0]["flights"][0]["from"]["iata"]


def test_a_fare_with_refund_fees_is_still_refundable():
    found = fares("PF", _origin("PF"))
    with_fees = [fare for fare in found if "hours before flight departure" in (fare.refund or "")]
    assert with_fees and all(fare.refundable is True for fare in with_fees)


def test_non_refundable_fares():
    found = fares("ONEAPI", _origin("ONEAPI"))
    assert found and all(fare.refundable is False for fare in found)


def test_unknown_when_not_sent():
    raw = {"ref_id": "r", "signature": "V|1", "passenger_fares": [{"traveler_type": "adult", "total_passenger": 1, "total_price": 100}]}
    fare = normalize.parse_fare(raw)
    assert fare is not None and fare.refundable is None
