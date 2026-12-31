"""gateway#102 / #104: the breakdown and cabin saved with a booking, as the booking detail returns them."""

from app.core.field_visibility import ALL, NONE
from app.db import bookings as store
from app.db import supplier_bookings
from app.services import admin_bookings

BREAKDOWN = {"booked_minor": 46_700, "searched_minor": 46_000, "base_fare_minor": 30_000, "discount_minor": 500,
             "supplier_taxes_minor": 7_111, "supplier_fees_minor": 8_222, "supplier_service_charges_minor": 0}
SEGMENT = {"direction": "outbound", "origin": "LHE", "destination": "KHI", "cabin_class": "economy", "baggage": "20 kg"}


def hold(**extra):
    return supplier_bookings.save_hold(
        provider="sooperfare", pnr="ABC123", supplier_ref="x", hold_expires_at=None, currency="PKR", selling_total_minor=46_700,
        supplier_total_minor=45_770, supplier_response={}, actor_user_id=None, audit={}, **extra)


def detail(reference, visibility):
    return admin_bookings.build_detail(admin_bookings.find_booking(store.list_dashboard_bookings(), reference), visibility)


def amounts(view):
    return {name: value["amount_minor"] for name, value in view.fare.model_dump(exclude_none=True).items()
            if name in ("booked_price", "searched_price", "price_difference", "base_fare", "taxes_and_fees", "discount", "taxes",
                        "fees", "service_charge")}


def test_breakdown_and_cabin_are_returned_and_supplier_parts_need_the_cost_permission(database):
    reference = hold(fare_breakdown=BREAKDOWN, itinerary=[SEGMENT])
    public = {"booked_price": 46_700, "searched_price": 46_000, "price_difference": 700, "base_fare": 30_000,
              "taxes_and_fees": 16_700, "discount": 500}
    plain = detail(reference, NONE)
    assert amounts(plain) == public and "7111" not in plain.model_dump_json()
    assert amounts(detail(reference, ALL)) == {**public, "taxes": 7_111, "fees": 8_222, "service_charge": 0}
    assert plain.itinerary[0].cabin == "economy"


def test_older_bookings_have_no_breakdown(database):
    view = detail(hold(), ALL)
    assert amounts(view) == {}


def test_a_request_keeps_its_breakdown(database):
    customer = supplier_bookings.CustomerRecord("Test", "Customer", "92", "3001234567", "ops@example.invalid")
    reference = supplier_bookings.save_request(
        provider="southair", currency="PKR", selling_total_minor=100, supplier_total_minor=90, actor_user_id=None, customer=customer,
        travelers=[], itinerary=[], details={}, fare_breakdown={"booked_minor": 100})
    assert amounts(detail(reference, NONE)) == {"booked_price": 100}
