"""A change or refund fee is shown in the currency SooperFare gives for that fee, not the fare's."""

from app.vendors.flights.sooperfare.normalize import parse_fare


def fare(*policies):
    return parse_fare({"ref_id": "r", "signature": "Light|L|1", "currency": {"code": "PKR"}, "is_refundable": True,
                       "passenger_fares": [{"traveler_type": "adult", "total_passenger": 1, "total_price": 100}], "fare_policies": list(policies)})


def policy(kind, text, price, currency):
    return {"type": kind, "traveler_type": "adult", "description": text, "price": price, **({"currency": currency} if currency is not ... else {})}


def test_each_fee_keeps_its_own_currency():
    found = fare(policy("refund", "Before departure refund", 225, {"code": "USD"}), policy("refund", "No-show refund", 1500, {"code": "PKR"}),
                 policy("exchange", "Change", 350, {"code": "SAR"}))
    assert found.refund == "Before departure refund: USD 225; No-show refund: Rs 1,500"
    assert found.change == "Change: SAR 350"


def test_a_fee_without_a_currency_uses_the_fares():
    for missing in (..., None, {}, {"code": None}):
        assert fare(policy("refund", "Anytime", 4500, missing)).refund == "Anytime: Rs 4,500"
